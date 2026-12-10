"""A container engine's command line (Docker or Podman), for container runtimes (decision 0008).

Jigworks doesn't run inside the container: it runs a build tool or a simulator there, through
the engine's client. Paths are mounted at the same place inside, so build directories,
artifacts and attachments need no translation (this needs a local engine). Environment values
go to the client process and the command line names only the variables (``-e NAME``), so a
value never shows in ``ps``. Every container is labelled with its owner, which the cleanup of a
dead owner's containers finds them by.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from jigworks.plan.models import ContainerRuntime

ENGINES = ("docker", "podman")
DERIVED_HOME = "/home/jigworks"
DERIVED_FORMAT = "2"  # bump when the derived image's Dockerfile changes
LABEL = "dev.jigworks"  # label prefix: dev.jigworks.owner, dev.jigworks.attempt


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
        self.image = runtime.image
        self._rootless: bool | None = None
        self.home = "/tmp"  # HOME for a --user container (a derived image has its own)

    @property
    def rootless(self) -> bool:
        """A rootless engine (rootless Docker, Podman as a user): root in the container is the
        calling user already, so ``--user`` would map files to a sub-uid instead."""
        if self._rootless is None:
            fmt = (
                "{{.Host.Security.Rootless}}"
                if self.name == "podman"
                else "{{json .SecurityOptions}}"
            )
            res = subprocess.run(
                [self.cli, "info", "--format", fmt], capture_output=True, text=True, check=False
            )
            out = res.stdout.strip().lower()
            self._rootless = res.returncode == 0 and ("rootless" in out or out == "true")
        return self._rootless

    def _common(
        self,
        cwd: Path | None,
        env: Iterable[str],
        mounts: Iterable[Path],
        labels: Mapping[str, str],
    ) -> list[str]:
        out: list[str] = []
        for k, v in sorted(labels.items()):
            out += ["--label", f"{LABEL}.{k}={v}"]
        for m in sorted({Path(p).resolve() for p in mounts}):
            out += ["-v", f"{m}:{m}"]
        if sys.platform.startswith("linux") and not self.rootless:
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
    ) -> list[str]:
        """``argv`` in a new container removed when it exits. ``env`` names variables whose
        values the caller gives the client process."""
        head = [self.cli, "run", "--rm"]
        if interactive:
            head.append("-i")
        if name:
            head += ["--name", name]
        return head + self._common(cwd, env, mounts, labels or {}) + [self.image, *argv]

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
    ) -> list[str]:
        head = [self.cli, "exec"] + (["-i"] if interactive else [])
        return head + self._common(cwd, env, (), {}) + [name, *argv]

    def with_requirements(self, requirements: Path) -> str:
        """Use an image derived from this one with ``requirements`` (a pip requirements file:
        a workspace's own Python packages, which the published images can't carry) installed,
        built once per (image, file content) and tagged by both. Returns the derived image's
        id; later ``run_argv``/``start`` use it."""
        digest = hashlib.sha256(DERIVED_FORMAT.encode() + b"\0" + self.image.encode())
        digest.update(b"\0" + requirements.read_bytes())
        key = digest.hexdigest()[:16]
        tag = f"jigworks-runtime:{key}"
        found = self._image_id(tag)
        if found is None:
            base = self.image
            if base.startswith("sha256:"):
                # BuildKit reads FROM sha256:... as a registry name: a local image (built
                # here, never pushed) is a base only by a local tag
                base = f"jigworks-runtime-base:{base.removeprefix('sha256:')[:16]}"
                subprocess.run(
                    [self.cli, "tag", self.image, base], capture_output=True, check=False
                )
            with tempfile.TemporaryDirectory(prefix="jw-runtime-") as ctx:
                shutil.copyfile(requirements, Path(ctx) / "requirements.txt")
                (Path(ctx) / "Dockerfile").write_text(
                    f"# derived by Jigworks: {self.image} + {requirements}\n"
                    f"FROM {base}\n"
                    "COPY requirements.txt /tmp/jigworks-requirements.txt\n"
                    "RUN pip install --no-cache-dir -r /tmp/jigworks-requirements.txt"
                    " && rm /tmp/jigworks-requirements.txt\n"
                    # a home any user can read, with what the image registered for root (the
                    # Zephyr SDK's CMake package): on Linux the build runs as the caller's uid
                    f"RUN mkdir -p {DERIVED_HOME}"
                    f" && if [ -d /root/.cmake ]; then cp -a /root/.cmake {DERIVED_HOME}/; fi"
                    f" && chmod -R a+rwX {DERIVED_HOME}\n"
                )
                res = subprocess.run(
                    [self.cli, "build", "-q", "-t", tag, ctx],
                    capture_output=True,
                    text=True,
                    check=False,
                )
            found = self._image_id(tag) if res.returncode == 0 else None
            if found is None:
                raise RuntimeUnavailable(
                    f"could not add {requirements.name} to {self.image}: "
                    f"{_last_line(res.stderr) or _last_line(res.stdout)}"
                )
        self.image = found
        self.home = DERIVED_HOME
        return found

    def _image_id(self, ref: str) -> str | None:
        res = subprocess.run(
            [self.cli, "image", "inspect", "--format", "{{.Id}}", ref],
            capture_output=True,
            text=True,
            check=False,
        )
        out = res.stdout.strip()
        return out if res.returncode == 0 and out.startswith("sha256:") else None

    def remove(self, name: str) -> bool:
        """Remove the container, running or not. False if there was none."""
        res = subprocess.run(
            [self.cli, "rm", "-f", name], capture_output=True, text=True, check=False
        )
        return res.returncode == 0 and "no such" not in res.stderr.lower()

    def labelled(self, **labels: str) -> list[str]:
        """Names of the containers carrying these labels, running or not."""
        argv = [self.cli, "ps", "-a", "--format", "{{.Names}}"]
        for k, v in sorted(labels.items()):
            argv += ["--filter", f"label={LABEL}.{k}={v}"]
        res = subprocess.run(argv, capture_output=True, text=True, check=False)
        return res.stdout.split() if res.returncode == 0 else []


# Runs a command in the container, writing its in-container pid to $0 first: killing the
# engine's client doesn't stop what it started, so a stop kills that pid inside.
PID_WRAPPER = 'echo $$ > "$0"; exec "$@"'


def kill_inside(engine: ContainerEngine, name: str, pidfile: Path, grace_s: float = 5) -> None:
    """Stop the process a ``PID_WRAPPER`` command started in container ``name``."""
    try:
        pid = int(pidfile.read_text().strip())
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


def _last_line(text: str) -> str:
    """The line that says what went wrong: the engine's ``ERROR`` line if there is one (Docker
    Desktop ends with a link to its dashboard), else the last."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    errors = [ln for ln in lines if ln.upper().startswith(("ERROR", "ERRO", "ERROR:"))]
    return (errors or lines or [""])[-1][:300]
