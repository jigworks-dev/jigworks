"""The ``native_sim`` provider: each topology node is a Zephyr native_sim executable.

A node behaves like the QEMU provider's: ``flash(image)`` picks the build's ``zephyr.exe``,
``power.on()`` starts it in its own process group with its UART on a PTY
(``-uart_stdinout``), and ``console`` reads and writes that PTY. Node ``i`` (in role
order) gets the attempt's seed plus ``i`` (``-seed``, when the app has the entropy driver that
takes it): distinct per node, and the same again when the attempt is rerun with its seed, so a run with the same images and seed replays the same way when
nothing outside the simulation (host networking) is involved.

The lifecycle (spec: Simulated topology lifecycle): a working directory per attempt; nodes
start when the test powers them; teardown kills every node's process group and checks they're
gone (``sim_cleanup_failed`` otherwise), then removes the working directory.
"""

from __future__ import annotations

import functools
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from jigworks.placement import Requirement
from jigworks.station.container import PID_WRAPPER, ContainerEngine, kill_inside
from jigworks.station.drivers.base import ActionLog, DriverError, FlashImage
from jigworks.station.handle import Node, StationHandle
from jigworks.station.network import NetNode, SimNetwork, TestNetwork
from jigworks.station.providers.qemu import QemuConsole, QemuFlash, QemuInstance, QemuPower


def requirements(target: str | None) -> list[Requirement]:
    """native_sim builds and runs on Linux (Zephyr's POSIX architecture), 32-bit unless the
    target is ``native_sim/native/64`` (decision 0009)."""
    reqs = [
        Requirement(
            "os",
            "linux",
            "native_sim",
            hint="a container runtime (runtime: { image: ... }) or a Linux coordinator runs it",
        )
    ]
    if not (target or "native_sim").endswith("/64"):
        reqs.append(
            Requirement(
                "arch",
                "x86",
                "native_sim",
                why="it's built 32-bit",
                hint="build native_sim/native/64, or use an amd64 image (emulated elsewhere)",
            )
        )
    return reqs


class NativeSimInstance(QemuInstance):
    def __init__(
        self,
        role: str,
        target: str,
        workdir: Path,
        actions: ActionLog,
        seed: int | None,
        extra_args: list[str] | None = None,
    ):
        super().__init__(target, workdir, actions, command=None)
        self.role = role
        self.seed = seed
        self.extra_args = list(extra_args or [])
        self.net: NetNode | None = None  # the node's place on an ip medium
        self.wrapper: list[str] = []  # runs the node inside the medium's namespace
        # A container runtime: (engine, container name); the node runs there through exec
        self.container: tuple[ContainerEngine, str] | None = None

    @property
    def pidfile(self) -> Path:
        return self.workdir / "node.pid"

    def argv(self) -> list[str]:
        if self.kernel is None:
            raise DriverError("no image: call flash() before power.on()", code="not_supported")
        argv = [str(self.kernel)]
        prefix: tuple[str, ...] = ()
        if self.container is not None:
            engine, name = self.container
            prefix = tuple(engine.exec_argv(name, [], interactive=False))
            self.wrapper = engine.exec_argv(
                name, ["sh", "-c", PID_WRAPPER, str(self.pidfile)], interactive=True
            )
        options = _options(self.kernel, prefix)
        # the UART on stdin/stdout, when the app has the native UART driver; without it (a
        # console-only app) output goes to stdout anyway, and the option makes it exit
        if "-uart_stdinout" in options or not options:
            argv.append("-uart_stdinout")
        if self.seed is not None and "-seed" in options:
            argv.append(f"-seed={self.seed}")
        if self.net is not None:
            argv += self.net.node_args(options)
        return [*self.wrapper, *argv, *self.extra_args]

    def stop(self, power_off: bool = True) -> None:
        if self.container is not None and self.proc is not None:
            kill_inside(*self.container, self.pidfile)  # the client's death doesn't reach it
        super().stop(power_off)


@functools.cache
def _options(exe: Path, prefix: tuple[str, ...] = ()) -> frozenset[str]:
    """The command-line options this executable accepts (``-seed`` only exists when the app has
    native_sim's entropy driver; passing an unknown option makes the executable exit).
    ``prefix`` runs it where it runs (a container)."""
    try:
        out = subprocess.run(
            [*prefix, str(exe), "--help"], capture_output=True, text=True, timeout=30, check=False
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return frozenset()
    return frozenset(re.findall(r"\[(-[\w-]+)", out))


class NativeSimConsole(QemuConsole):
    name = "native_sim"
    PRIME = b""  # native_sim's UART reads stdin directly; nothing is lost


class NativeSimPower(QemuPower):
    name = "native_sim"


class NativeSimFlash(QemuFlash):
    name = "native_sim"

    def flash(self, image: FlashImage) -> None:
        with self.actions.track(self.name, "flash"):
            exe = image.pick("zephyr.exe", ".exe")
            if exe is None:
                raise DriverError(
                    "no zephyr.exe in the artifact: is the build's target native_sim?",
                    code="sim_setup_failed",
                )
            if not exe.stat().st_mode & 0o111:
                exe.chmod(exe.stat().st_mode | 0o755)  # the artifact store drops the mode
            self.instance.kernel = exe
            if self.instance.powered:
                self.instance.stop(power_off=False)
                self.instance.start()

    def device_id(self) -> str | None:
        inst = self.instance
        assert isinstance(inst, NativeSimInstance)
        return f"native_sim:{inst.role}"


class NativeSim:
    """The simulated instances (and network) of one attempt, for teardown."""

    def __init__(
        self,
        workdir: Path,
        instances: dict[str, NativeSimInstance],
        network: SimNetwork | None = None,
        container: tuple[ContainerEngine, str] | None = None,
    ):
        self.workdir = workdir
        self.instances = instances
        self.network = network
        self.container = container

    def stop(self) -> None:
        for inst in self.instances.values():
            inst.stop()
        if self.network is not None:
            self.network.stop()
        if self.container is not None:
            engine, name = self.container
            engine.remove(name)

    def verify_stopped(self) -> list[str]:
        """Roles whose process is still alive, ``network`` if its namespace is, and
        ``container`` if the attempt's container is (empty when cleanup worked)."""
        left = [r for r, i in self.instances.items() if not i.verify_stopped()]
        if self.network is not None and not self.network.verify_stopped():
            left.append("network")
        if self.container is not None:
            engine, name = self.container
            if name in engine.labelled():
                left.append("container")
        if not left:
            shutil.rmtree(self.workdir, ignore_errors=True)
        return left


def open_native_sim(
    roles: list[str],
    target: str,
    workdir: Path,
    attachments: Path | None,
    seed: int | None,
    actions: ActionLog | None = None,
    medium: dict[str, Any] | None = None,
    container: tuple[ContainerEngine, str] | None = None,
) -> tuple[StationHandle, NativeSim]:
    """The nodes of one attempt. With ``container`` (a started container: decision 0008) they
    run in it, and teardown removes it."""
    actions = actions or ActionLog(path=attachments / "driver-actions.log" if attachments else None)
    network = None
    if medium is not None and medium.get("kind") in ("ip", "ethernet"):
        network = SimNetwork(workdir / "net", actions, container=container)
        network.start()
        try:
            network.build(roles, list(medium.get("impairments") or []))
        except BaseException:
            network.stop()
            raise
    instances: dict[str, NativeSimInstance] = {}
    nodes: dict[str, Node] = {}
    for i, role in enumerate(roles):
        # Each node its own seed: nodes drawing the same "random" values (a random MAC, with
        # CONFIG_ETH_NATIVE_TAP_RANDOM_MAC) would collide on the network.
        node_seed = None if seed is None else seed + i
        inst = NativeSimInstance(role, target, workdir / role, actions, node_seed)
        log = attachments / f"console-{role}.log" if attachments else None
        console = NativeSimConsole(inst, log, actions)
        console.open()
        if network is not None:
            inst.net = network.nodes[role]
            if container is None:  # in a container, the node is in the network already
                inst.wrapper = network.enter()
        inst.container = container
        instances[role] = inst
        nodes[role] = Node(
            role,
            target,
            {"target": target, "provider": "native_sim"},
            NativeSimPower(inst, actions),
            NativeSimFlash(inst, actions),
            console,
            actions,
        )
    handle = StationHandle(id=f"native_sim/{target}", nodes=nodes, actions=actions)
    if network is not None:
        handle.extra["network"] = TestNetwork(network)
    return handle, NativeSim(workdir, instances, network, container)
