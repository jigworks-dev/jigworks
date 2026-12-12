"""A scripted Linux board on a real ``Console`` (decision 0012, M6 step 2): U-Boot, a kernel,
getty and a shell, from what the FRDM-IMX93 prints (Dec 2026). Power-on starts the boot; what
the board does next depends on what it's sent, as on the real one.

``fail_at``: where the boot stops (``bootloader``, ``kernel``, ``login``, ``shell``) or
``panic`` (the kernel panics after starting).
"""

from __future__ import annotations

import base64
import re
import shlex
import threading

from jigworks.station.drivers.base import Console

UBOOT = (
    "U-Boot SPL 2025.04-g99518e6b6f20 (Feb 02 2026 - 05:52:54 +0000)\r\n"
    "PMIC: PCA9451A\r\nDDR: 3733MTS\r\n"
    "U-Boot 2025.04-g99518e6b6f20 (Feb 02 2026 - 05:52:54 +0000)\r\n\r\n"
    "Model: NXP i.MX93 11X11 FRDM board\r\n"
    "Hit any key to stop autoboot:  2 "
)
KERNEL = (
    "Starting kernel ...\r\n\r\n"
    "[    0.000000] Booting Linux on physical CPU 0x0000000000 [0x412fd050]\r\n"
    "[    0.000000] Linux version 6.18.54-lts-next (oe-user@oe-host) #1 SMP PREEMPT\r\n"
    "[    1.200000] Run /sbin/init as init process\r\n"
)
PANIC = "[    1.300000] Kernel panic - not syncing: VFS: Unable to mount root fs on unknown-block(179,2)\r\n"
LOGIN = "\r\nPoky (Yocto Project Reference Distro) 6.0.4 imx93-11x11-lpddr4x-frdm ttyLP0\r\n\r\nimx93-11x11-lpddr4x-frdm login: "


class FakeBoard:
    def __init__(
        self,
        *,
        fail_at: str | None = None,
        uboot: bool = True,
        usb: bool = True,
        recovery: str | None = "ready",
    ):
        self.fail_at = fail_at
        # what ptest-runner prints on this board, and its exit code
        self.ptest_output = (
            "BEGIN: /usr/lib/zlib/ptest\nPASS: example\nDURATION: 1\nEND: /usr/lib/zlib/ptest\n"
        )
        self.ptest_rc = 0
        self.ptest_cmds: list[str] = []
        # the recovery Linux at the end of the eMMC (decision 0012, amendment 1): "ready", "hang"
        # (starts, never says ready) or None (no FIT image there)
        self.recovery = recovery
        self.usb = usb  # False: U-Boot can't start fastboot (the board's first U-Boot)
        self.uboot = uboot
        self.state = "off"
        self.bootdelay_s = 0.15
        self._lock = threading.RLock()
        self.files: dict[str, bytes] = {}
        self.sent: list[str] = []
        self.console = _BoardConsole(self)
        self.console.open()
        self.power = _Power(self)

    def say(self, text: str) -> None:
        self.console._feed(text.encode())

    def power_on(self) -> None:
        if self.state != "off":
            return
        if self.uboot:
            if self.fail_at == "bootloader":
                self.state = "dead"
                return
            self.say(UBOOT)
            self.state = "autoboot"
            # the countdown: no key within it, and U-Boot boots the kernel itself
            t = threading.Timer(self.bootdelay_s, self._autoboot)
            t.daemon = True
            t.start()
        else:
            self._boot_kernel()

    def _autoboot(self) -> None:
        with self._lock:
            if self.state == "autoboot":
                self.say("\r\n")
                self._boot_kernel()

    def _boot_kernel(self) -> None:
        if self.fail_at == "kernel":
            self.state = "dead"
            return
        self.say(KERNEL)
        if self.fail_at == "reset":  # power lost mid-boot, back 10 s later: U-Boot boots it again
            self.say(UBOOT if self.uboot else "")
            self.say(KERNEL)
        if self.fail_at == "panic":
            self.say(PANIC)
            self.state = "dead"
            return
        if self.fail_at == "login":
            self.state = "dead"
            return
        self.say(LOGIN)
        self.state = "login"

    def fastboot_done(self) -> None:
        """The host's ``FB: done``: U-Boot leaves fastboot and prints its prompt."""
        with self._lock:
            if self.state == "fastboot":
                self.say("\r\nu-boot=> ")
                self.state = "uboot"

    def receive(self, data: str) -> None:
        with self._lock:
            self.sent.append(data)
            for line in data.splitlines(keepends=True):
                self._line(line)

    def _line(self, line: str) -> None:
        text = line.rstrip("\r\n")
        if self.state == "autoboot":
            self.say("\r\n0\r\nu-boot=> ")
            self.state = "uboot"
        elif self.state == "uboot":
            self.say(line.replace("\n", "\r\n"))
            if text == "boot":
                self._boot_kernel()
            elif text.startswith("mmc read") and "bootm" in text:
                if self.recovery is None:
                    self.say(
                        "Wrong Image Format for bootm command\r\nERROR: can't get kernel image!\r\nu-boot=> "
                    )
                else:
                    # as the real one: its kernel's banner too (a later boot must not take it
                    # for its own)
                    self.say("## Loading kernel from FIT Image\r\nStarting kernel ...\r\n")
                    self.say(KERNEL)
                    if self.recovery == "no-usbnet":
                        self.say("JW-RECOVERY-FAILED: usbnet\r\nJW-RECOVERY-READY 6.18.54\r\n")
                    if self.recovery == "ready":
                        self.say("JW-RECOVERY-READY 6.18.54-lts-next\r\n")
                    self.state = "recovery"
            elif text.startswith("fastboot") and not self.usb:
                self.say(
                    "Failed to configure default pinctrl\r\nFailed to initialize board for USB\r\n"
                    "USB init failed: -19\r\nu-boot=> "
                )
            elif text.startswith("fastboot"):
                self.state = "fastboot"  # silent until the host sends "done"
            else:
                self.say(f"ran {text}\r\nu-boot=> ")
        elif self.state == "login":
            self.say(line.replace("\n", "\r\n"))
            if text == "":
                self.say(LOGIN.split("\r\n")[-1])
            elif text == "root" and self.fail_at != "shell":
                self.say("root@imx93-11x11-lpddr4x-frdm:~# ")
                self.state = "shell"
        elif self.state == "shell":
            self.say(line.replace("\n", "\r\n"))  # the tty's echo
            self.say(self._run(text))

    def _run(self, text: str) -> str:
        m = re.match(r"^(?P<cmd>.*); echo (?P<marker>JW-RC-\d+)=\$\?$", text)
        prompt = "JW-SHELL# "
        if text.startswith("ptest-runner") and text.endswith("; echo JW-PTEST-RC=$?"):
            self.ptest_cmds.append(text)
            out = self.ptest_output.replace("\n", "\r\n")
            return out + f"JW-PTEST-RC={self.ptest_rc}\r\n" + prompt
        if text.startswith("dmesg -n 1; PS1="):
            return prompt
        if not m:
            return prompt
        cmd, marker = m["cmd"], m["marker"]
        out, rc = self._exec(cmd)
        return out + f"{marker}={rc}\r\n" + prompt

    def _exec(self, cmd: str) -> tuple[str, int]:
        args = shlex.split(cmd.replace(">>", " >> ").replace(">", " > ").replace(" >  > ", " >> "))
        if args[:1] == ["uname"]:
            return "Linux\r\n", 0
        if args[:1] == ["false"]:
            return "", 1
        if args[:1] == [":"] and args[1:2] == [">"]:
            self.files[args[2]] = b""
            return "", 0
        if args[:1] == ["echo"] and ">>" in args:
            i = args.index(">>")
            self.files[args[i + 1]] = (
                self.files.get(args[i + 1], b"") + (" ".join(args[1:i]) + "\n").encode()
            )
            return "", 0
        if args[:2] == ["base64", "-d"]:
            src, dst = args[2], args[4]
            self.files[dst] = base64.b64decode(b"".join(self.files[src].split()))
            del self.files[src]
            return "", 0
        if args[:1] == ["base64"]:
            if args[1] not in self.files:
                return f"base64: {args[1]}: No such file or directory\r\n", 1
            b = base64.b64encode(self.files[args[1]]).decode()
            return "\r\n".join(b[i : i + 76] for i in range(0, len(b), 76)) + "\r\n", 0
        return f"sh: {args[0]}: not found\r\n", 127


class _BoardConsole(Console):
    name = "console"

    def __init__(self, board: FakeBoard):
        super().__init__()
        self.board = board

    def _write(self, data: bytes) -> None:
        self.board.receive(data.decode())


class _Power:
    name = "fake"

    def __init__(self, board: FakeBoard):
        self.board = board

    def on(self) -> None:
        self.board.power_on()

    def off(self) -> None:
        self.board.state = "off"

    def cycle(self) -> None:
        self.off()
        self.on()
