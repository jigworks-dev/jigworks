"""oeqa on a board (decision 0012, section 6): the build's testexport run on the station's host,
through a local port forwarded to the board's SSH (station/oetest.py). The runner's board path
is in test_recovery.py, on the scripted board."""

from __future__ import annotations

import socket
import tarfile
import textwrap
import threading
from pathlib import Path

import pytest

from jigworks.station import oetest
from jigworks.station.drivers.base import DriverError

# A stand-in oe-test: reaches the target through --target-ip (the forward), says hello to the
# "board", and records what the board echoed as a result, as oe-test's --json-result-dir does.
FAKE_OE_TEST = textwrap.dedent(
    """\
    import argparse, json, os, socket, sys, time
    p = argparse.ArgumentParser()
    p.add_argument("cmd")
    for a in ("--target-type", "--target-ip", "--server-ip", "--test-data-file",
              "--packages-manifest", "--json-result-dir", "--output-log"):
        p.add_argument(a)
    p.add_argument("--run-tests", nargs="+", default=[])
    a = p.parse_args()
    assert a.cmd == "runtime" and a.target_type == "simpleremote", a
    assert os.path.exists(a.test_data_file) and os.path.exists(a.packages_manifest)
    if "hang" in a.run_tests:
        time.sleep(30)
    host, port = a.target_ip.split(":")
    s = socket.create_connection((host, int(port)))
    s.sendall(b"SSH-2.0-oe-test\\n")
    got = s.recv(100).decode().strip()
    os.makedirs(a.json_result_dir)
    status = "PASSED" if got == "SSH-2.0-oe-test" else "FAILED"
    result = {f"{t}.{t.title()}Test.test_{t}": {"status": status, "duration": 0.5}
              for t in a.run_tests}
    json.dump({"runtime_core-image-minimal_frdm_20261211": {"result": result}},
              open(os.path.join(a.json_result_dir, "testresults.json"), "w"))
    open(a.output_log, "w").write("RESULTS: " + " ".join(a.run_tests) + "\\n")
    """
)


@pytest.fixture
def board():
    """An "SSH server" on the IPv6 loopback that echoes: the board at its link-local address."""
    srv = socket.create_server(("::1", 0), family=socket.AF_INET6)
    port = srv.getsockname()[1]

    def serve():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            with c:
                while data := c.recv(4096):
                    c.sendall(data)

    threading.Thread(target=serve, daemon=True).start()
    yield port
    srv.close()


def export(tmp_path: Path, oe_test: str | None = FAKE_OE_TEST) -> Path:
    root = tmp_path / "src" / "testexport-core-image-minimal"
    (root / "data").mkdir(parents=True)
    (root / "data" / "testdata.json").write_text("{}")
    (root / "data" / "manifest").write_text("busybox aarch64 1.37\n")
    if oe_test is not None:
        (root / "oe-test").write_text(oe_test)
    tar = tmp_path / "testexport.tar.gz"
    with tarfile.open(tar, "w:gz") as t:
        t.add(root, arcname=root.name)
    return tar


def test_the_forward_reaches_an_ipv6_scoped_host(board):
    fwd = oetest.Forward("::1", board)
    try:
        with socket.create_connection(("127.0.0.1", fwd.port), timeout=5) as c:
            c.sendall(b"hello")
            assert c.recv(5) == b"hello"
    finally:
        fwd.close()


def test_oe_test_runs_against_the_board_through_the_forward(tmp_path, board, monkeypatch):
    monkeypatch.setattr(oetest, "SSH_PORT", board)
    got = oetest.run_oe_test(export(tmp_path), "::1", ["ssh", "date"], 30, tmp_path / "w")
    assert got.rc == 0, got.log
    (run,) = got.results.values()
    assert run["result"] == {
        "ssh.SshTest.test_ssh": {"status": "PASSED", "duration": 0.5},
        "date.DateTest.test_date": {"status": "PASSED", "duration": 0.5},
    }
    assert got.log == "RESULTS: ssh date\n"


def test_an_export_without_oe_test_is_bad_config(tmp_path):
    with pytest.raises(DriverError) as e:
        oetest.run_oe_test(export(tmp_path, None), "::1", [], 30, tmp_path / "w")
    assert e.value.code == "bad_config" and "no oe-test" in str(e.value)


def test_oe_test_that_doesnt_finish_is_test_timeout(tmp_path, board, monkeypatch):
    monkeypatch.setattr(oetest, "SSH_PORT", board)
    with pytest.raises(DriverError) as e:
        oetest.run_oe_test(export(tmp_path), "::1", ["hang"], 1, tmp_path / "w")
    assert e.value.code == "test_timeout"
