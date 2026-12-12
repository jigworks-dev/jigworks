"""The recovery flash driver (decision 0012, amendment 1): U-Boot starts a recovery Linux from
the end of the eMMC, which takes the image over SSH. On a scripted board and a fake ssh."""

from __future__ import annotations

from pathlib import Path

import pytest

from jigworks.station import linux
from jigworks.station.drivers import make_flash
from jigworks.station.drivers import recovery as rec
from jigworks.station.drivers.base import ActionLog, DriverError, ExecResult, FlashImage
from jigworks.station.drivers.recovery import RecoveryFlash, read_bmap
from jigworks.station.handle import Node
from tests.helpers.linuxboard import FakeBoard

WIC = "core-image-minimal-imx93-11x11-lpddr4x-frdm.rootfs.wic.zst"
BMAP = "core-image-minimal-imx93-11x11-lpddr4x-frdm.rootfs.wic.bmap"
H1, H2 = "a" * 64, "b" * 64
BMAP_XML = f"""<?xml version="1.0" ?>
<bmap version="2.0">
    <ImageSize> 1031881728 </ImageSize>
    <BlockSize> 4096 </BlockSize>
    <BlocksCount> 251924 </BlocksCount>
    <MappedBlocksCount> 554 </MappedBlocksCount>
    <ChecksumType> sha256 </ChecksumType>
    <BlockMap>
        <Range chksum="{H1}"> 0-4 </Range>
        <Range chksum="{H2}"> 8-556 </Range>
    </BlockMap>
</bmap>
"""
REAL_FIND_INTERFACE = rec.find_interface  # before the fixture replaces them
REAL_HAS_LINK_LOCAL = rec.has_link_local
RECOVERY_BLOCK = 60547072  # the last 256 MiB of the FRDM's 29.1 GiB eMMC


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    s = linux.BOOTLOADER
    monkeypatch.setattr(linux, "BOOTLOADER", linux.Stage(s.name, s.pattern, 0.5, s.code))
    monkeypatch.setattr(linux, "UBOOT_PROMPT_TIMEOUT_S", 0.5)
    monkeypatch.setattr(RecoveryFlash, "READY_TIMEOUT_S", 0.3)
    monkeypatch.setattr(RecoveryFlash, "LINK_TIMEOUT_S", 0.3)
    monkeypatch.setattr(
        rec, "find_interface", lambda usb: "enp0s21f0u1u2i1" if usb == "1-1.2" else None
    )
    monkeypatch.setattr(rec, "has_link_local", lambda iface: True)


class FakeSsh:
    """The bench host's side: the write (sh -c 'ssh … < image') and the read-back hashes."""

    def __init__(self, board: FakeBoard, hashes: tuple[str, ...] = (H1, H2), write_rc: int = 0):
        self.board, self.hashes, self.write_rc = board, hashes, write_rc
        self.calls: list[list[str]] = []

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        assert self.board.state == "recovery", "ssh before the recovery Linux was up"
        if argv[0] == "sh":
            return ExecResult(
                self.write_rc, "dd: error writing '/dev/mmcblk0'\n" if self.write_rc else ""
            )
        return ExecResult(0, "".join(h + "\n" for h in self.hashes))


def node_with(board: FakeBoard, ssh: FakeSsh, **settings) -> Node:
    settings = {"usb": "1-1.2", "recovery_block": RECOVERY_BLOCK, **settings}
    flash = RecoveryFlash(exec_=ssh, actions=ActionLog(), **settings)
    return Node("dut", None, {}, board.power, flash, board.console, ActionLog())


def image(tmp_path: Path, *names: str, bmap: str = BMAP_XML) -> FlashImage:
    files = {}
    for n in names:
        (tmp_path / n).write_text(bmap if n.endswith(".bmap") else "x")
        files[n] = tmp_path / n
    return FlashImage(artifact="a1", files=files)


def test_writes_the_image_from_the_recovery_linux_and_checks_it(tmp_path):
    board = FakeBoard()
    ssh = FakeSsh(board)
    node_with(board, ssh).flash(image(tmp_path, WIC, BMAP, "imx-boot"))
    # U-Boot read the FIT from the end of the eMMC and booted it
    sent = "".join(board.sent)
    assert f"mmc read 0x90000000 {RECOVERY_BLOCK:#x} 0x30000; bootm 0x90000000" in sent
    write, verify = ssh.calls
    cmd = write[2]
    assert "root@fe80::4a:57ff:fe00:2%enp0s21f0u1u2i1" in cmd
    assert "zstd -dc | dd of=/dev/mmcblk0 bs=4M conv=fsync" in cmd
    assert "ServerAliveInterval=5" in cmd  # a board that loses power is noticed in ~15 s
    assert cmd.endswith(f"< {tmp_path / WIC}")
    assert "skip=0 count=5 2>/dev/null | head -c 20480 |" in verify[-1]
    assert "skip=8 count=549 2>/dev/null | head -c 2248704 |" in verify[-1]


def test_a_differing_range_is_image_write_failed(tmp_path):
    board = FakeBoard()
    with pytest.raises(DriverError) as e:
        node_with(board, FakeSsh(board, hashes=(H1, "c" * 64))).flash(image(tmp_path, WIC, BMAP))
    assert e.value.code == "image_write_failed" and "8-556" in str(e.value)


def test_a_lost_connection_mid_write_says_so(tmp_path):
    board = FakeBoard()
    ssh = FakeSsh(board, write_rc=255)
    with pytest.raises(DriverError) as e:
        node_with(board, ssh).flash(image(tmp_path, WIC, BMAP))
    assert e.value.code == "image_write_failed"
    assert "connection to the board's recovery Linux failed or was lost" in str(e.value)


def test_a_failed_write_is_image_write_failed(tmp_path):
    board = FakeBoard()
    with pytest.raises(DriverError) as e:
        node_with(board, FakeSsh(board, write_rc=1)).flash(image(tmp_path, WIC, BMAP))
    assert e.value.code == "image_write_failed" and "error writing" in (e.value.detail or "")


def test_an_image_reaching_the_recovery_blocks_is_refused_before_anything_runs(tmp_path):
    board = FakeBoard()
    ssh = FakeSsh(board)
    with pytest.raises(DriverError) as e:
        node_with(board, ssh, recovery_block=1000).flash(image(tmp_path, WIC, BMAP))
    assert e.value.code == "bad_config" and "recovery Linux" in str(e.value)
    assert board.state == "off" and ssh.calls == []


def test_no_recovery_linux_on_the_emmc_says_so(tmp_path):
    board = FakeBoard(recovery=None)
    with pytest.raises(DriverError) as e:
        node_with(board, FakeSsh(board)).flash(image(tmp_path, WIC))
    assert e.value.code == "recovery_timeout" and "no recovery Linux" in str(e.value)


def test_a_recovery_linux_that_never_gets_ready_is_recovery_timeout(tmp_path):
    board = FakeBoard(recovery="hang")
    with pytest.raises(DriverError) as e:
        node_with(board, FakeSsh(board)).flash(image(tmp_path, WIC))
    assert e.value.code == "recovery_timeout" and "didn't start" in str(e.value)


def test_a_recovery_linux_whose_usb_link_failed_says_so(tmp_path):
    board = FakeBoard(recovery="no-usbnet")
    ssh = FakeSsh(board)
    with pytest.raises(DriverError) as e:
        node_with(board, ssh).flash(image(tmp_path, WIC))
    assert e.value.code == "recovery_timeout" and "usbnet didn't" in str(e.value)
    assert ssh.calls == []


def test_no_usb_network_interface_is_recovery_timeout(tmp_path):
    board = FakeBoard()
    ssh = FakeSsh(board)
    with pytest.raises(DriverError) as e:
        node_with(board, ssh, usb="1-1.4").flash(image(tmp_path, WIC))
    assert e.value.code == "recovery_timeout" and "1-1.4" in str(e.value)
    assert ssh.calls == []


def test_uboots_silence_is_bootloader_timeout(tmp_path):
    board = FakeBoard(fail_at="bootloader")
    with pytest.raises(DriverError) as e:
        node_with(board, FakeSsh(board)).flash(image(tmp_path, WIC))
    assert e.value.code == "bootloader_timeout"


def test_a_board_left_running_is_power_cycled_into_uboot(tmp_path):
    board = FakeBoard()
    node = node_with(board, FakeSsh(board))
    node.flash(image(tmp_path, WIC, BMAP))
    assert board.state == "recovery"
    node.flash(image(tmp_path, WIC, BMAP))  # again, from the running recovery Linux
    assert board.state == "recovery"


def test_the_last_range_is_hashed_only_as_far_as_the_image_goes(tmp_path):
    board = FakeBoard()
    ssh = FakeSsh(board)
    # the FRDM image: 1033847808 bytes, its last 4096-byte block only a quarter used
    short = BMAP_XML.replace("1031881728", str(556 * 4096 + 1024))
    node_with(board, ssh).flash(image(tmp_path, WIC, BMAP, bmap=short))
    assert "skip=8 count=549 2>/dev/null | head -c 2245632 |" in ssh.calls[-1][-1]


def test_an_interface_without_an_address_yet_is_waited_for_then_recovery_timeout(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(rec, "has_link_local", lambda iface: False)
    board = FakeBoard()
    ssh = FakeSsh(board)
    with pytest.raises(DriverError) as e:
        node_with(board, ssh).flash(image(tmp_path, WIC))
    assert e.value.code == "recovery_timeout" and "no link-local address" in str(e.value)
    assert ssh.calls == []


def test_has_link_local_skips_tentative_addresses(tmp_path):
    p = tmp_path / "if_inet6"
    p.write_text(
        "fe80000000000000004a57fffe000001 07 40 20 c0 enx024a57000001\n"
        "fe800000000000004e796efffe284fbf 03 40 20 80 wlp1s0\n"
        "fd7a115ce1a000000000000000b936f0 04 80 00 80 wlp1s0\n"
    )
    assert REAL_HAS_LINK_LOCAL("enx024a57000001", path=str(p)) is False  # 0xc0: tentative
    assert REAL_HAS_LINK_LOCAL("wlp1s0", path=str(p)) is True
    assert REAL_HAS_LINK_LOCAL("eth9", path=str(p)) is False
    assert REAL_HAS_LINK_LOCAL("wlp1s0", path=str(tmp_path / "missing")) is False


def test_read_bmap(tmp_path):
    p = tmp_path / "a.bmap"
    p.write_text(BMAP_XML)
    assert read_bmap(p) == (1031881728, 4096, [(0, 4, H1), (8, 556, H2)])


def test_find_interface_by_usb_port(tmp_path):
    (tmp_path / "1-1.2:1.0" / "net" / "enp0s21f0u1u2i1").mkdir(parents=True)
    real = REAL_FIND_INTERFACE
    assert real("1-1.2", root=str(tmp_path)) == "enp0s21f0u1u2i1"
    assert real("1-1.3", root=str(tmp_path)) is None


def test_the_driver_comes_from_inventory():
    from jigworks.station.inventory import Device

    dev = Device.model_validate(
        {
            "role": "dut",
            "target": "imx93",
            "flash": {"driver": "recovery", "usb": "1-1.2", "recovery_block": "0x39BE000"},
        }
    )
    flash = make_flash(dev.flash, dev, ActionLog())
    assert isinstance(flash, RecoveryFlash) and flash.recovery_block == 0x39BE000


def _ptest_spec(tmp_path: Path, files: dict[str, Path]):
    from jigworks.runners.spec import AttemptSpec, NodeImage

    return AttemptSpec(
        run_id="r",
        job_id="j",
        job_key="k",
        attempt=1,
        attempt_dir=str(tmp_path / "attempt"),
        results_root=str(tmp_path / "results"),
        plan_root=str(tmp_path),
        plan_name="yocto-qemu",
        test={
            "id": "ptest-frdm",
            "runner": "ptest",
            "build": "frdm",
            "packages": ["zlib"],
            "variants": {"hw": {"provider": "lab"}},
        },
        variant="hw",
        provider="lab",
        target="imx93-11x11-lpddr4x-frdm",
        nodes={
            "dut": NodeImage(
                build="frdm", artifact="sha256:a", files={k: str(v) for k, v in files.items()}
            )
        },
        timeout_s=60,
        work_dir=str(tmp_path / "work"),
    )


def _record():
    from jigworks.records.models import TestRecord

    return TestRecord(
        test_id="yocto-qemu/ptest-frdm", job_id="j", run_id="r", status="passed", started_at="t"
    )


def test_ptest_on_a_board_writes_it_then_boots_through_uboot(tmp_path):
    from jigworks.runners import ptest
    from jigworks.station.handle import StationHandle

    board = FakeBoard()
    node = node_with(board, FakeSsh(board))
    assert node.bootloader  # a recovery-flashed board boots through U-Boot
    img = image(tmp_path, WIC, BMAP, "imx-boot")
    (tmp_path / "attempt" / "attachments").mkdir(parents=True)  # as the attempt makes it
    rec = ptest.run(
        _ptest_spec(tmp_path, dict(img.files)),
        StationHandle("my-bench/frdm-imx93-a", {"dut": node}, ActionLog()),
        _record(),
    )
    assert rec.status == "passed", (rec.message, rec.diagnoses)
    assert board.ptest_cmds == ["ptest-runner zlib; echo JW-PTEST-RC=$?"]
    assert [c.name for c in rec.cases] == ["ptest:zlib"]
    # flashed through the recovery Linux, then power-cycled into U-Boot and the image
    out = board.console.output
    assert out.index("JW-RECOVERY-READY") < out.rindex("U-Boot") < out.rindex("Linux version")


def test_ptest_on_a_board_whose_write_fails_is_broken(tmp_path):
    from jigworks.runners import ptest
    from jigworks.station.handle import StationHandle

    board = FakeBoard(recovery=None)
    node = node_with(board, FakeSsh(board))
    img = image(tmp_path, WIC, BMAP)
    rec = ptest.run(
        _ptest_spec(tmp_path, dict(img.files)),
        StationHandle("s", {"dut": node}, ActionLog()),
        _record(),
    )
    assert rec.status == "broken"
    assert [(d.code, d.kind) for d in rec.diagnoses] == [("recovery_timeout", "station")]


def _oeqa_spec(tmp_path: Path, files: dict[str, Path]):
    spec = _ptest_spec(tmp_path, files)
    spec.test = {
        "id": "oeqa-frdm",
        "runner": "oeqa",
        "build": "frdm",
        "args": ["ping", "ssh"],
        "variants": {"hw": {"provider": "lab"}},
    }
    return spec


def test_oeqa_on_a_board_writes_boots_and_runs_the_export_over_its_link(tmp_path, monkeypatch):
    from jigworks.runners import oeqa
    from jigworks.station import oetest
    from jigworks.station.handle import StationHandle

    seen = {}

    def fake_run(export, host, suites, timeout, workdir):
        seen.update(export=Path(export).name, host=host, suites=suites, state=board.state)
        result = {
            "ping.PingTest.test_ping": {"status": "PASSED", "duration": 0.1},
            "ssh.SSHTest.test_ssh": {"status": "FAILED", "log": "Permission denied"},
        }
        return oetest.OeTestResult(1, {"runtime_x": {"result": result}}, "the log", 3.0)

    monkeypatch.setattr(oetest, "run_oe_test", fake_run)
    board = FakeBoard()
    node = node_with(board, FakeSsh(board))
    img = image(tmp_path, WIC, BMAP, "testexport.tar.gz")
    rec_ = oeqa.run_on_board(
        _oeqa_spec(tmp_path, dict(img.files)),
        StationHandle("s", {"dut": node}, ActionLog()),
        _record(),
    )
    # the image was written and booted, then the export ran against the board's address
    assert seen == {
        "export": "testexport.tar.gz",
        "host": "fe80::4a:57ff:fe00:2%enp0s21f0u1u2i1",
        "suites": ["ping", "ssh"],
        "state": "shell",
    }
    assert rec_.status == "failed" and rec_.message == "1 failed: oeqa:ssh/SSHTest.test_ssh"
    assert [c.name for c in rec_.cases] == ["oeqa:ping", "oeqa:ssh"]
    assert [p.name for p in rec_.phases] == ["boot", "oe-test"]
    assert (tmp_path / "attempt" / "attachments" / "oeqa.log").read_text() == "the log"


def test_oeqa_on_a_board_without_an_export_is_broken_before_writing_it(tmp_path):
    from jigworks.runners import oeqa
    from jigworks.station.handle import StationHandle

    board = FakeBoard()
    ssh = FakeSsh(board)
    img = image(tmp_path, WIC, BMAP)
    rec_ = oeqa.run_on_board(
        _oeqa_spec(tmp_path, dict(img.files)),
        StationHandle("s", {"dut": node_with(board, ssh)}, ActionLog()),
        _record(),
    )
    assert rec_.status == "broken" and "testexport" in (rec_.message or "")
    assert [d.code for d in rec_.diagnoses] == ["bad_config"]
    assert ssh.calls == [] and board.state == "off"


def test_a_remote_board_gets_only_the_files_its_flash_driver_reads():
    from jigworks.station.drivers import flash_files

    frdm = {
        n: Path(n)
        for n in (
            WIC,
            BMAP,
            "Image",
            "imx-boot",
            "jigworks-recovery-imx93-11x11-lpddr4x-frdm.itb",
            "imx93-11x11-frdm-imx93-11x11-lpddr4x-frdm.dtb",
            "testexport.tar.gz",
            "core-image-minimal-imx93-11x11-lpddr4x-frdm.rootfs.manifest",
        )
    }
    assert set(flash_files("recovery", frdm)) == {WIC, BMAP}
    assert set(flash_files("fastboot", frdm)) == {WIC, "imx-boot"}
    assert flash_files("west", frdm) == frdm  # others: everything


def test_a_linux_boards_canary_writes_and_boots_the_known_good_image(tmp_path):
    from jigworks.station.canary import _linux_canary

    board = FakeBoard()
    ssh = FakeSsh(board)
    img = image(tmp_path, WIC, BMAP)  # the .bmap beside the image is used to check the write
    got = _linux_canary(node_with(board, ssh), img.files[WIC], "login:", 0.0)
    assert got.ok, got.message
    assert "booted to a shell" in got.message and board.state == "shell"
    assert len(ssh.calls) == 2  # the write, then the check of the .bmap's ranges


def test_a_linux_boards_canary_that_doesnt_boot_says_where_it_stopped(tmp_path, monkeypatch):
    from jigworks.station.canary import _linux_canary

    monkeypatch.setattr(linux, "LOGIN", linux.Stage("login", r"login: ?", 0.5, "login_timeout"))

    board = FakeBoard(fail_at="login")
    got = _linux_canary(
        node_with(board, FakeSsh(board)), image(tmp_path, WIC).files[WIC], "login:", 0.0
    )
    assert not got.ok and got.code == "login_timeout"


def test_oeqa_on_a_board_whose_link_is_gone_after_boot_is_a_network_setup_failure(
    tmp_path, monkeypatch
):
    # the USB cable pulled once the test image is up: the lab, not the code, and not the
    # recovery Linux either (that one was fine)
    from jigworks.runners import oeqa
    from jigworks.station.handle import StationHandle

    board = FakeBoard()
    monkeypatch.setattr(
        rec, "find_interface", lambda usb: None if board.state == "shell" else "enp0s21f0u1u2i1"
    )
    monkeypatch.setattr(rec.RecoveryFlash, "LINK_TIMEOUT_S", 0.3)
    node = node_with(board, FakeSsh(board))
    img = image(tmp_path, WIC, BMAP, "testexport.tar.gz")
    rec_ = oeqa.run_on_board(
        _oeqa_spec(tmp_path, dict(img.files)),
        StationHandle("s", {"dut": node}, ActionLog()),
        _record(),
    )
    assert rec_.status == "broken"
    assert [(d.code, d.kind) for d in rec_.diagnoses] == [("network_setup_failed", "station")]
    assert "didn't appear on USB port 1-1.2" in rec_.message
