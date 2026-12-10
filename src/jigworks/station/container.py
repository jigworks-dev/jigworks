"""A container engine's command line (Docker or Podman), for container runtimes (decision 0008).

Jigworks doesn't run inside the container: it runs a build tool or a simulator there, through
the engine's client. Paths are mounted at the same place inside, so build directories,
artifacts and attachments need no translation (this needs a local engine). Environment values
go to the client process and the command line names only the variables (``-e NAME``), so a
value never shows in ``ps``. Every container is labelled with its owner, which the cleanup of a
dead owner's containers finds them by.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from jigworks.plan.models import ContainerRuntime

ENGINES = ("docker", "podman")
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
        if sys.platform.startswith("linux"):
            # files written to the mounts belong to the user, not root; such a user has no
            # passwd entry, so no home. (Docker Desktop and Podman machine map ownership
            # themselves, and root keeps its home, where an image may have registered things:
            # the Zephyr SDK's CMake package.)
            out += ["--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp"]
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
    return next((ln.strip() for ln in reversed(text.splitlines()) if ln.strip()), "")
