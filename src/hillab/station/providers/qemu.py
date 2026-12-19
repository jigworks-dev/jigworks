"""The ``qemu`` provider: a node handle backed by a QEMU process.

* ``flash(image)`` records which kernel to boot.
* ``power.on()`` starts QEMU in its own process group with stdio on a PTY; ``off()`` kills the group.
* ``console`` reads and writes that PTY.

The QEMU command line comes from the build (``ninja -t commands run``, captured into the artifact
metadata, or a ``qemu-command.json`` written by a custom build command), with ``{kernel}`` and
``{workdir}`` placeholders. A small built-in table covers common targets as a fallback.

A Yocto image (one with a ``*.qemuboot.conf``) boots through its build's own ``runqemu``,
from a boot dir laid out in the attempt's work dir (``build/yocto.py``, decision 0011).
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from hillab.placement import Requirement
from hillab.station.drivers.base import ActionLog, Console, DriverError, FlashImage
from hillab.station.handle import Node, StationHandle

BUILTIN_COMMANDS: dict[str, list[str]] = {
    "qemu_cortex_m3": [
        "qemu-system-arm",
        "-cpu",
        "cortex-m3",
        "-machine",
        "lm3s6965evb",
        "-nographic",
        "-vga",
        "none",
        "-net",
        "none",
        "-icount",
        "shift=6,align=off,sleep=off",
        "-rtc",
        "clock=vm",
        "-serial",
        "mon:stdio",
        "-kernel",
        "{kernel}",
    ],
    "qemu_x86": [
        "qemu-system-i386",
        "-m",
        "32",
        "-cpu",
        "qemu32,+nx,+pae",
        "-machine",
        "q35",
        "-device",
        "isa-debug-exit,iobase=0xf4,iosize=0x04",
        "-nographic",
        "-no-reboot",
        "-net",
        "none",
        "-serial",
        "mon:stdio",
        "-kernel",
        "{kernel}",
    ],
    "qemu_riscv32": [
        "qemu-system-riscv32",
        "-nographic",
        "-machine",
        "virt",
        "-bios",
        "none",
        "-net",
        "none",
        "-serial",
        "mon:stdio",
        "-kernel",
        "{kernel}",
    ],
    "qemu_cortex_a53": [
        "qemu-system-aarch64",
        "-cpu",
        "cortex-a53",
        "-nographic",
        "-machine",
        "virt,secure=on,gic-version=3",
        "-net",
        "none",
        "-serial",
        "mon:stdio",
        "-kernel",
        "{kernel}",
    ],
}


def requirements(target: str | None = None) -> list[Requirement]:
    """QEMU runs wherever it's installed; which ``qemu-system-*`` a build runs is in its
    build (often the Zephyr SDK's own), so there's nothing to require before it's built."""
    return []


def capture_qemu_command(build_dir: Path) -> list[str] | None:
    """The QEMU argv for this build, with ``{kernel}``/``{workdir}`` placeholders, if knowable."""
    hook = build_dir / "qemu-command.json"
    if hook.exists():
        return list(json.loads(hook.read_text(encoding="utf-8")))
    if not (build_dir / "build.ninja").exists() or shutil.which("ninja") is None:
        return None
    try:
        out = subprocess.run(
            ["ninja", "-C", str(build_dir), "-t", "commands", "run"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in reversed(out.splitlines()):
        if "qemu-system-" not in line:
            continue
        cmd = line.split("&&")[-1].strip()
        argv = shlex.split(cmd)
        result = []
        for arg in argv:
            arg = arg.replace(str(build_dir / "zephyr" / "zephyr.elf"), "{kernel}")
            arg = arg.replace(str(build_dir), "{workdir}")
            result.append(arg)
        return result
    return None


def _pty_chardev(argv: list[str]) -> list[str]:
    """Make sure the guest's console is on stdio, which we attach to a PTY."""
    joined = " ".join(argv)
    if "stdio" in joined:
        return argv
    return [*argv, "-serial", "mon:stdio"]


class QemuInstance:
    def __init__(
        self,
        target: str,
        workdir: Path,
        actions: ActionLog,
        command: list[str] | None,
        qemu_bin: str | None = None,
    ):
        self.target = target
        self.workdir = workdir
        self.actions = actions
        self.command = command
        self.qemu_bin = qemu_bin
        self.kernel: Path | None = None
        self.powered = False  # like a board: powered with no image does nothing until flashed
        self.proc: subprocess.Popen[bytes] | None = None
        self.master_fd: int | None = None
        self.console: QemuConsole | None = None
        self.boot: Path | None = None  # a Yocto image's boot dir: runqemu's argv is complete

    def argv(self) -> list[str]:
        if self.boot is not None and self.command is not None:
            return list(self.command)
        base = self.command or BUILTIN_COMMANDS.get(self.target.split("/")[0])
        if base is None:
            raise DriverError(
                f"don't know how to start QEMU for {self.target!r}; build it with west so the command can be captured",
                code="sim_setup_failed",
            )
        if self.kernel is None:
            raise DriverError("no image: call flash() before power.on()", code="not_supported")
        argv = [
            a.replace("{kernel}", str(self.kernel)).replace("{workdir}", str(self.workdir))
            for a in base
        ]
        if self.qemu_bin:
            argv[0] = self.qemu_bin
        return _pty_chardev(argv)

    def start(self) -> None:
        self.powered = True
        if self.kernel is None:
            return
        if self.proc is not None and self.proc.poll() is None:
            return
        argv = self.argv()
        if shutil.which(argv[0]) is None and not os.path.exists(argv[0]):
            raise DriverError(f"{argv[0]} not found on PATH", code="tool_missing")
        # imported here: placement and plan checks import this module on Windows too
        import pty
        import termios

        master, slave = pty.openpty()
        attrs = termios.tcgetattr(slave)
        attrs[3] &= ~termios.ECHO  # no local echo of what we send
        termios.tcsetattr(slave, termios.TCSANOW, attrs)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.proc = subprocess.Popen(
            argv,
            stdin=slave,
            stdout=slave,
            stderr=subprocess.STDOUT,
            cwd=self.workdir,
            start_new_session=True,
        )
        os.close(slave)
        from hillab.station.children import register

        register(self.proc.pid, type(self).__name__)
        self.master_fd = master
        if self.console is not None:
            self.console._attach(master)

    def stop(self, power_off: bool = True) -> None:
        if power_off:
            self.powered = False
        if self.console is not None:
            self.console._detach()
        if self.proc is not None:
            if self.proc.poll() is None:
                # macOS answers EPERM, not ESRCH, for a group whose processes just exited (and
                # are not yet reaped): a simulated node may end on its own at any moment.
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(self.proc.pid, signal.SIGTERM)
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(self.proc.pid, signal.SIGKILL)
                    self.proc.wait(timeout=5)
            self.proc = None
        if self.master_fd is not None:
            with contextlib.suppress(OSError):
                os.close(self.master_fd)
            self.master_fd = None

    def verify_stopped(self) -> bool:
        return self.proc is None

    def cleanup(self) -> None:
        """Remove a Yocto image's boot dir (its decompressed rootfs is hundreds of MB)."""
        if self.boot is not None:
            shutil.rmtree(self.boot.parent, ignore_errors=True)
            self.boot = None


class QemuConsole(Console):
    name = "qemu"

    def __init__(self, instance: QemuInstance, log_path: Path | None, actions: ActionLog):
        super().__init__(log_path, actions)
        self.instance = instance
        instance.console = self
        self._fd: int | None = None
        self._thread: threading.Thread | None = None
        self._gen = 0
        self._primed = False

    def _open(self) -> None:
        if self.instance.master_fd is not None:
            self._attach(self.instance.master_fd)

    def _attach(self, fd: int) -> None:
        self._gen += 1
        gen = self._gen
        self._fd = fd
        self._primed = False
        self._thread = threading.Thread(
            target=self._reader, args=(fd, gen), daemon=True, name="qemu-console"
        )
        self._thread.start()

    def _detach(self) -> None:
        self._gen += 1
        self._fd = None

    def _reader(self, fd: int, gen: int) -> None:
        import select

        while not self._closed and gen == self._gen:
            try:
                r, _, _ = select.select([fd], [], [], 0.1)
                if not r:
                    continue
                data = os.read(fd, 4096)
            except OSError:
                return  # QEMU exited or the PTY closed
            if not data:
                return
            self._feed(data)

    # Observed with QEMU 10.0 (lm3s6965evb, mux'ed stdio console): the first chunk written to
    # a freshly started QEMU's console never reaches the guest, whatever its size. Prime it with a
    # NUL, which shells ignore, so the test's first command isn't lost.
    PRIME = b"\x00"
    PRIME_SETTLE_S = 0.1

    def _write(self, data: bytes) -> None:
        if self._fd is None:
            raise DriverError(f"{self.name} node is not running", code="not_supported")
        if self.PRIME and not self._primed:
            os.write(self._fd, self.PRIME)
            time.sleep(self.PRIME_SETTLE_S)
            self._primed = True
        os.write(self._fd, data)


class QemuPower:
    name = "qemu"

    def __init__(self, instance: QemuInstance, actions: ActionLog):
        self.instance = instance
        self.actions = actions

    def on(self) -> None:
        with self.actions.track(self.name, "on", self.instance.target):
            self.instance.start()

    def off(self) -> None:
        with self.actions.track(self.name, "off", self.instance.target):
            self.instance.stop()

    def cycle(self) -> None:
        with self.actions.track(self.name, "cycle", self.instance.target):
            self.instance.stop()
            self.instance.start()


class QemuFlash:
    name = "qemu"

    def __init__(self, instance: QemuInstance, actions: ActionLog):
        self.instance = instance
        self.actions = actions

    def flash(self, image: FlashImage) -> None:
        with self.actions.track(self.name, "flash"):
            if image.pick(".qemuboot.conf") is not None:
                self._yocto(image)
                return
            kernel = image.pick("zephyr.elf", ".elf", ".exe", ".bin")
            if kernel is None:
                raise DriverError(
                    "no .elf in the artifact to boot in QEMU", code="sim_setup_failed"
                )
            self.instance.kernel = kernel
            if self.instance.powered:
                self.instance.stop(power_off=False)
                self.instance.start()  # like a real board: flashing resets into the new image

    def _yocto(self, image: FlashImage) -> None:
        from hillab.build import yocto

        inst = self.instance
        if image.build_dir is None:
            raise DriverError("the image has no build dir to boot from", code="sim_setup_failed")
        if inst.powered:
            inst.stop(power_off=False)
        try:
            argv, conf = yocto.boot_dir(
                image.files, image.build_dir, inst.target, inst.workdir / "boot"
            )
        except (OSError, subprocess.CalledProcessError) as e:
            raise DriverError(
                f"can't lay out the image for QEMU: {e}", code="sim_setup_failed"
            ) from e
        inst.command, inst.kernel, inst.boot = argv, conf, conf
        if inst.powered:
            inst.start()

    def erase(self) -> None:
        self.instance.kernel = None

    def reset(self) -> None:
        with self.actions.track(self.name, "reset"):
            self.instance.stop(power_off=False)
            self.instance.start()

    def device_id(self) -> str | None:
        return f"qemu:{self.instance.target}"


def open_qemu(
    target: str,
    workdir: Path,
    attachments: Path | None,
    command: list[str] | None,
    actions: ActionLog | None = None,
    qemu_bin: str | None = None,
) -> tuple[StationHandle, QemuInstance]:
    actions = actions or ActionLog(path=attachments / "driver-actions.log" if attachments else None)
    inst = QemuInstance(target, workdir, actions, command, qemu_bin)
    console = QemuConsole(inst, attachments / "console-dut.log" if attachments else None, actions)
    console.open()
    node = Node(
        "dut",
        target,
        {"target": target, "provider": "qemu"},
        QemuPower(inst, actions),
        QemuFlash(inst, actions),
        console,
        actions,
    )
    return StationHandle(id=f"qemu/{target}", nodes={"dut": node}, actions=actions), inst
