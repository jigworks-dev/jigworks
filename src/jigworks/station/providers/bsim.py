"""The ``bsim`` provider: a topology's nodes as BabbleSim devices on one simulated 2.4 GHz PHY
(Phase 2b M4, D31).

* Opening the topology starts the PHY (``bs_2G4_phy_v1``) for as many devices as it has nodes,
  under a simulation id of the attempt's own; it waits for every device to connect.
* ``flash(image)`` picks the node's ``zephyr.exe`` (a ``*_bsim`` build); ``power.on()`` starts it
  as device ``i`` (in role order), with its stdout on the node's console. A BabbleSim device
  can't leave the simulation and rejoin: powering a node on again is ``not_supported``.
* Seeds: the PHY gets the attempt's seed, device ``i`` the seed plus ``i + 1`` (``-rs``), so a
  rerun with the same seed replays the same radio conditions.
* The simulation is bounded (``sim_length``, simulated time, default 60 s): BabbleSim runs far
  faster than real time (10 simulated seconds of a BLE connection take ~0.1 s), so an unbounded
  one would flood the consoles. When it ends the devices exit and their consoles hold the whole
  run; ``expect()`` reads it as usual. Console lines carry BabbleSim's prefix
  (``d_00: @00:00:01.000000  ``: device and simulated time).
* Teardown stops the devices, then the PHY; the PHY's radio dumps (``results/<simulation id>``)
  move to the attempt's ``radio/`` attachments, and BabbleSim's FIFOs
  (``/tmp/bs_<user>/<simulation id>``) are removed. Processes that outlive teardown are
  ``sim_cleanup_failed``.

BabbleSim itself comes from ``$BSIM_OUT_PATH`` (``bin/bs_2G4_phy_v1``), as Zephyr's ``*_bsim``
builds need it too.
"""

from __future__ import annotations

import getpass
import os
import shutil
import subprocess
from pathlib import Path

from jigworks.placement import Requirement
from jigworks.station.children import register
from jigworks.station.container import PID_WRAPPER, ContainerEngine, kill_inside
from jigworks.station.drivers.base import ActionLog, DriverError, FlashImage
from jigworks.station.handle import Node, StationHandle
from jigworks.station.providers.qemu import QemuConsole, QemuFlash, QemuInstance, QemuPower

PHY = "bs_2G4_phy_v1"
DEFAULT_SIM_LENGTH_S = 60.0


def requirements(target: str | None = None) -> list[Requirement]:
    """BabbleSim builds and runs only on x86-64 Linux (decision 0009)."""
    return [
        Requirement(
            "os",
            "linux",
            "bsim",
            hint="a container runtime (runtime: { image: ... }) or a Linux coordinator runs it",
        ),
        Requirement(
            "arch",
            "x86_64",
            "BabbleSim",
            why="each library is also built 32-bit, and its crypto library is OpenSSL for i386",
            hint="use an amd64 image; on Apple silicon, Docker Desktop runs one under emulation",
        ),
    ]


def bsim_out_path() -> Path:
    out = os.environ.get("BSIM_OUT_PATH")
    if not out:
        raise DriverError(
            "BSIM_OUT_PATH is not set: point it at BabbleSim (e.g. ~/zephyrproject/tools/bsim)",
            code="sim_setup_failed",
        )
    phy = Path(out) / "bin" / PHY
    if not phy.exists():
        raise DriverError(
            f"{phy} not found: build BabbleSim (make everything in $BSIM_OUT_PATH)",
            code="sim_setup_failed",
        )
    return Path(out)


def fifo_dir(sim_id: str) -> Path:
    return Path("/tmp") / f"bs_{getpass.getuser()}" / sim_id


class BsimDevice(QemuInstance):
    def __init__(
        self,
        role: str,
        index: int,
        target: str,
        sim_id: str,
        bin_dir: Path,
        actions: ActionLog,
        seed: int | None,
    ):
        super().__init__(target, bin_dir, actions, command=None)
        self.role = role
        self.index = index
        self.sim_id = sim_id
        self.seed = seed
        self.started = False
        # A container runtime: (engine, container name); the device runs there through exec
        self.container: tuple[ContainerEngine, str] | None = None
        self.pidfile: Path | None = None

    def argv(self) -> list[str]:
        if self.kernel is None:
            raise DriverError("no image: call flash() before power.on()", code="not_supported")
        argv = [str(self.kernel), f"-s={self.sim_id}", f"-d={self.index}"]
        if self.seed is not None:
            argv.append(f"-rs={self.seed}")
        if self.container is not None and self.pidfile is not None:
            engine, name = self.container
            wrap = ["sh", "-c", PID_WRAPPER, str(self.pidfile)]
            return engine.exec_argv(name, [*wrap, *argv], interactive=True)
        return argv

    def stop(self, power_off: bool = True) -> None:
        if self.container is not None and self.pidfile is not None and self.proc is not None:
            kill_inside(*self.container, self.pidfile)  # the client's death doesn't reach it
        super().stop(power_off)

    def start(self) -> None:
        if self.started and self.kernel is not None:
            if self.proc is not None and self.proc.poll() is None:
                return
            raise DriverError(
                f"node {self.role!r} already joined the simulation: a BabbleSim device can't "
                "be restarted (power it on once, after flashing)",
                code="not_supported",
            )
        super().start()
        if self.proc is not None:
            self.started = True


class BsimConsole(QemuConsole):
    name = "bsim"
    PRIME = b""


class BsimPower(QemuPower):
    name = "bsim"


class BsimFlash(QemuFlash):
    name = "bsim"

    def flash(self, image: FlashImage) -> None:
        with self.actions.track(self.name, "flash"):
            exe = image.pick("zephyr.exe", ".exe")
            if exe is None:
                raise DriverError(
                    "no zephyr.exe in the artifact: is the build's target a *_bsim board?",
                    code="sim_setup_failed",
                )
            if not exe.stat().st_mode & 0o111:
                exe.chmod(exe.stat().st_mode | 0o755)
            inst = self.instance
            assert isinstance(inst, BsimDevice)
            if inst.started:
                raise DriverError(
                    f"node {inst.role!r} already joined the simulation: flash it before "
                    "powering it on, once",
                    code="not_supported",
                )
            inst.kernel = exe
            if inst.powered:
                inst.start()

    def erase(self) -> None:
        raise DriverError("a BabbleSim node can't be erased", code="not_supported")

    def reset(self) -> None:
        raise DriverError(
            "a BabbleSim device can't be reset (it would leave the simulation)",
            code="not_supported",
        )

    def device_id(self) -> str | None:
        inst = self.instance
        assert isinstance(inst, BsimDevice)
        return f"bsim:{inst.role}"


class BsimSimulation:
    """The PHY and devices of one attempt, for teardown."""

    def __init__(
        self,
        sim_id: str,
        phy: subprocess.Popen[bytes],
        devices: dict[str, BsimDevice],
        results: Path,
        attachments: Path | None,
        container: tuple[ContainerEngine, str] | None = None,
        phy_pidfile: Path | None = None,
    ):
        self.sim_id = sim_id
        self.phy = phy
        self.devices = devices
        self.results = results
        self.attachments = attachments
        self.container = container
        self.phy_pidfile = phy_pidfile

    def stop(self) -> None:
        for d in self.devices.values():
            d.stop()
        if self.container is not None and self.phy_pidfile is not None:
            kill_inside(*self.container, self.phy_pidfile)
        if self.phy.poll() is None:
            self.phy.terminate()
            try:
                self.phy.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.phy.kill()
                self.phy.wait(timeout=5)
        if self.container is not None:
            engine, name = self.container
            engine.remove(name)  # its FIFOs (in its /tmp) go with it

    def verify_stopped(self) -> list[str]:
        """What outlived teardown: roles, ``phy``, or ``fifos`` that couldn't be removed."""
        left = [r for r, d in self.devices.items() if not d.verify_stopped()]
        if self.phy.poll() is None:
            left.append("phy")
        if self.results.exists():
            if self.attachments is not None:
                shutil.move(str(self.results), str(self.attachments / "radio"))
            else:
                shutil.rmtree(self.results, ignore_errors=True)
        if self.container is not None:
            engine, name = self.container
            if name in engine.labelled():
                left.append("container")
            return left
        fifos = fifo_dir(self.sim_id)
        if fifos.exists():
            shutil.rmtree(fifos, ignore_errors=True)
            if fifos.exists():
                left.append("fifos")
        return left


def open_bsim(
    roles: list[str],
    target: str,
    sim_id: str,
    attachments: Path | None,
    seed: int | None,
    sim_length_s: float | None = DEFAULT_SIM_LENGTH_S,
    actions: ActionLog | None = None,
    container: tuple[ContainerEngine, str] | None = None,
    out: Path | None = None,
    workdir: Path | None = None,
) -> tuple[StationHandle, BsimSimulation]:
    """The PHY and devices of one attempt. With ``container`` (a started container: decision
    0008) they run in it, BabbleSim from ``out`` (built in the runtime), and teardown removes
    it; ``workdir`` (mounted in it) holds their pid files."""
    actions = actions or ActionLog(path=attachments / "driver-actions.log" if attachments else None)
    out = out or bsim_out_path()
    bin_dir = out / "bin"
    results = out / "results" / sim_id
    for stale in (fifo_dir(sim_id), results):  # a stale simulation of the same id
        shutil.rmtree(stale, ignore_errors=True)
    phy_argv = [str(bin_dir / PHY), f"-s={sim_id}", f"-D={len(roles)}"]
    if seed is not None:
        phy_argv.append(f"-rs={seed}")
    phy_argv.append(f"-sim_length={int((sim_length_s or DEFAULT_SIM_LENGTH_S) * 1e6)}")
    phy_log = attachments / "phy.log" if attachments else None
    phy_pidfile = None
    if container is not None:
        assert workdir is not None
        workdir.mkdir(parents=True, exist_ok=True)
        phy_pidfile = workdir / "phy.pid"
        engine, name = container
        wrap = ["sh", "-c", PID_WRAPPER, str(phy_pidfile)]
        run_argv = engine.exec_argv(name, [*wrap, *phy_argv], cwd=bin_dir, interactive=False)
    else:
        run_argv = phy_argv
    with actions.track("bsim", "phy", " ".join(phy_argv[1:])):
        logf = phy_log.open("wb") if phy_log else subprocess.DEVNULL
        phy = subprocess.Popen(
            run_argv,
            cwd=bin_dir,
            stdout=logf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        if phy_log:
            logf.close()  # type: ignore[union-attr]
    register(phy.pid, "bsim_phy", [fifo_dir(sim_id), results])
    devices: dict[str, BsimDevice] = {}
    nodes: dict[str, Node] = {}
    for i, role in enumerate(roles):
        dev = BsimDevice(
            role, i, target, sim_id, bin_dir, actions, None if seed is None else seed + i + 1
        )
        console = BsimConsole(
            dev, attachments / f"console-{role}.log" if attachments else None, actions
        )
        console.open()
        if container is not None:
            assert workdir is not None
            dev.container = container
            dev.pidfile = workdir / f"{role}.pid"
        devices[role] = dev
        nodes[role] = Node(
            role,
            target,
            {"target": target, "provider": "bsim"},
            BsimPower(dev, actions),
            BsimFlash(dev, actions),
            console,
            actions,
        )
    handle = StationHandle(id=f"bsim/{sim_id}", nodes=nodes, actions=actions)
    return handle, BsimSimulation(
        sim_id, phy, devices, results, attachments, container, phy_pidfile
    )
