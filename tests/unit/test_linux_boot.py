"""The Linux boot sequence and the console shell (decision 0012, M6 step 2), on a scripted
board (tests/helpers/linuxboard.py)."""

from __future__ import annotations

import pytest

from jigworks.station import linux
from jigworks.station.linux import BootFailed, BootSequence, ConsoleShell, Stage
from tests.helpers.linuxboard import FakeBoard


@pytest.fixture(autouse=True)
def short_timeouts(monkeypatch):
    """A stage that never comes fails in a second, not minutes. Not less: the fake board's
    autoboot is a 0.15 s timer, and a loaded macOS runner wakes it late (0.3 s flaked)."""
    t = 1.0
    for name in ("BOOTLOADER", "KERNEL", "KERNEL_AFTER_BOOTLOADER", "LOGIN"):
        s = getattr(linux, name)
        monkeypatch.setattr(linux, name, Stage(s.name, s.pattern, t, s.code))
    monkeypatch.setattr(linux, "SHELL_TIMEOUT_S", t)
    monkeypatch.setattr(linux, "UBOOT_PROMPT_TIMEOUT_S", t)


def test_a_board_boots_through_uboot_to_a_root_shell():
    b = FakeBoard()
    result = BootSequence(b.console, b.power).to_shell()
    assert list(result.reached) == ["bootloader", "kernel", "login", "shell"]
    assert b.state == "shell"
    assert "dmesg -n 1; PS1='JW-SHELL# '\n" in b.sent


def test_qemu_has_no_bootloader_stage():
    b = FakeBoard(uboot=False)
    result = BootSequence(b.console, b.power, bootloader=False).to_shell()
    assert "bootloader" not in result.reached and b.state == "shell"


def test_stopping_in_uboot_then_booting_from_there():
    b = FakeBoard()
    seq = BootSequence(b.console, b.power)
    seq.to_bootloader()
    assert b.state == "uboot"
    assert "ran mmc list" in seq.uboot("mmc list")
    seq.to_shell(from_bootloader=True)
    assert b.state == "shell"


@pytest.mark.parametrize(
    ("fail_at", "uboot", "code", "stage"),
    [
        ("bootloader", True, "bootloader_timeout", "bootloader"),
        ("kernel", True, "bootloader_timeout", "kernel"),  # U-Boot ran, no kernel started
        ("kernel", False, "kernel_timeout", "kernel"),  # QEMU: no bootloader stage
        ("panic", True, "kernel_panic", "login"),
        # power lost mid-boot: the second boot's login prompt isn't taken for the first's
        ("reset", True, "unexpected_reset", "login"),
        ("login", True, "login_timeout", "login"),
        ("shell", True, "shell_timeout", "shell"),
    ],
)
def test_each_boot_failure_names_its_step(fail_at, uboot, code, stage):
    b = FakeBoard(fail_at=fail_at, uboot=uboot)
    with pytest.raises(BootFailed) as e:
        BootSequence(b.console, b.power, bootloader=uboot).to_shell()
    assert (e.value.code, e.value.stage) == (code, stage)
    if code == "kernel_panic":
        assert "Unable to mount root fs" in str(e.value)


def test_uboot_without_a_prompt_is_a_bootloader_timeout():
    b = FakeBoard()
    seq = BootSequence(b.console, b.power)
    seq.to_bootloader()
    with pytest.raises(BootFailed) as e:
        seq.uboot("fastboot 0", timeout_s=0.3)  # it doesn't come back by itself
    assert e.value.code == "bootloader_timeout"


def test_the_console_shell_runs_commands_with_their_exit_codes():
    b = FakeBoard()
    BootSequence(b.console, b.power).to_shell()
    sh = ConsoleShell(b.console)
    r = sh.run("uname")
    assert (r.rc, r.output) == (0, "Linux\n")
    assert sh.run("false").rc == 1
    assert sh.run("nosuchtool").rc == 127


def test_the_console_shell_copies_files_both_ways(tmp_path):
    b = FakeBoard()
    BootSequence(b.console, b.power).to_shell()
    sh = ConsoleShell(b.console)
    sh.CHUNK = 16  # several lines, as a real file takes
    data = bytes(range(256)) * 3
    (tmp_path / "blob").write_bytes(data)
    sh.put(tmp_path / "blob", "/tmp/blob")
    assert b.files["/tmp/blob"] == data and "/tmp/blob.jw-b64" not in b.files
    assert sh.get("/tmp/blob") == data
    with pytest.raises(linux.ShellError) as e:
        sh.get("/tmp/missing")
    assert e.value.code == "command_failed"


def test_ssh_that_never_answers_is_ssh_unreachable(monkeypatch):
    import subprocess

    def refuse(*a, **k):
        return subprocess.CompletedProcess(
            a[0], 255, "", "ssh: connect to host x port 22: Connection refused"
        )

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr("time.sleep", lambda s: None)
    with pytest.raises(BootFailed) as e:
        linux.SshShell("192.0.2.1").wait_reachable(timeout_s=0.05)
    assert e.value.code == "ssh_unreachable" and "Connection refused" in str(e.value)


def test_ssh_runs_commands_as_root_without_host_key_checks(monkeypatch):
    import subprocess

    seen = {}

    def ok(argv, **k):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, "hi\n", "")

    monkeypatch.setattr(subprocess, "run", ok)
    r = linux.SshShell("169.254.7.2").run("echo hi")
    assert (r.rc, r.output) == (0, "hi\n")
    assert "root@169.254.7.2" in seen["argv"] and "StrictHostKeyChecking=no" in seen["argv"]


def test_qemu_has_no_bootloader_banner_to_take_for_a_reset():
    b = FakeBoard(fail_at="reset", uboot=False)  # the kernel twice, no U-Boot
    BootSequence(b.console, b.power, bootloader=False).to_shell()
    assert b.state == "shell"


def test_a_boot_only_reads_what_came_after_its_power_on():
    # A remote board's console on the coordinator: the write ran on the agent (U-Boot, the
    # recovery Linux's kernel) and nothing here read past it. Those lines must not be taken
    # for this boot's, nor this boot's U-Boot for a reset.
    from tests.helpers.linuxboard import KERNEL, UBOOT

    b = FakeBoard()
    b.say(UBOOT + "\r\nStarting kernel ...\r\n" + KERNEL + "JW-RECOVERY-READY\r\n")
    r = BootSequence(b.console, b.power, bootloader=True).to_shell()
    assert b.state == "shell" and set(r.reached) >= {"bootloader", "kernel", "login"}
