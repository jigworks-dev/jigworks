"""Yocto's exported runtime tests against a board on this host (decision 0012, section 6).

The build's ``testexport`` (``testexport.tar.gz``: ``oe-test``, oeqa, bitbake's lib, the image's
test data) is unpacked here and ``oe-test runtime`` runs with a ``simpleremote`` target. The
board is reached at its address on this host's link to it (an IPv6 link-local address for the
``recovery`` driver's USB network), which oeqa can't use as is: its ``scp`` targets are
``user@ip:path``, and ssh refuses a bracketed address. So a local port is forwarded to the
board's SSH and oeqa targets ``127.0.0.1:<port>``. oeqa then skips its ping test ("localhost
detected"), as it does for QEMU's user-mode network; SSH and everything over it is tested.
"""

from __future__ import annotations

import contextlib
import json
import socket
import subprocess
import sys
import tarfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jigworks.station.drivers.base import DriverError

SSH_PORT = 22


class Forward:
    """``127.0.0.1:<port>`` -> ``host:port`` (any address ``getaddrinfo`` takes, ``%scope``
    included), one thread pair per connection, until closed."""

    def __init__(self, host: str, port: int = 22):
        self.target = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0]
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self._conns: list[socket.socket] = []
        self._closed = False
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while not self._closed:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            family, kind, proto, _, addr = self.target
            upstream = socket.socket(family, kind, proto)
            try:
                upstream.connect(addr)
            except OSError:
                client.close()
                upstream.close()
                continue
            self._conns += [client, upstream]
            for a, b in ((client, upstream), (upstream, client)):
                threading.Thread(target=self._pump, args=(a, b), daemon=True).start()

    @staticmethod
    def _pump(src: socket.socket, dst: socket.socket) -> None:
        try:
            while data := src.recv(65536):
                dst.sendall(data)
        except OSError:
            pass
        with contextlib.suppress(OSError):
            dst.shutdown(socket.SHUT_WR)

    def close(self) -> None:
        self._closed = True
        with contextlib.suppress(OSError):
            self.listener.close()
        for c in self._conns:
            with contextlib.suppress(OSError):
                c.close()


@dataclass
class OeTestResult:
    rc: int
    results: dict[str, Any]  # testresults.json
    log: str
    duration_s: float

    def to_wire(self) -> dict[str, Any]:
        return {
            "rc": self.rc,
            "results": self.results,
            "log": self.log,
            "duration_s": self.duration_s,
        }


def _unpack(tarball: Path, dest: Path) -> Path:
    """Unpack the export; return the directory holding ``oe-test``."""
    with tarfile.open(tarball) as tar:
        tar.extractall(dest, filter="data")
    found = sorted(dest.glob("oe-test")) or sorted(dest.glob("*/oe-test"))
    if not found:
        raise DriverError(
            f"{tarball.name} holds no oe-test: is it the build's testexport.tar.gz?",
            code="bad_config",
        )
    return found[0].parent


def run_oe_test(
    tarball: Path, host: str, suites: list[str], timeout: float, workdir: Path
) -> OeTestResult:
    """Run the export's runtime tests (``suites``; none: every one it has) against ``host``."""
    workdir.mkdir(parents=True, exist_ok=True)
    root = _unpack(tarball, workdir / "export")
    out = workdir / "results"
    log = workdir / "oe-test.log"
    fwd = Forward(host, SSH_PORT)
    argv = [
        sys.executable,
        str(root / "oe-test"),
        "runtime",
        "--target-type",
        "simpleremote",
        "--target-ip",
        f"127.0.0.1:{fwd.port}",
        "--server-ip",
        "127.0.0.1",
        "--test-data-file",
        str(root / "data" / "testdata.json"),
        "--packages-manifest",
        str(root / "data" / "manifest"),
        "--json-result-dir",
        str(out),
        "--output-log",
        str(log),
    ]
    if suites:
        argv += ["--run-tests", *suites]
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            argv,
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=timeout,
        )
        rc, text = proc.returncode, proc.stdout
    except subprocess.TimeoutExpired as e:
        partial = (
            e.output if isinstance(e.output, str) else (e.output or b"").decode(errors="replace")
        )
        raise DriverError(
            f"oe-test didn't finish within {timeout:.0f}s",
            code="test_timeout",
            detail=partial[-4000:],
        ) from e
    finally:
        fwd.close()
    results: dict[str, Any] = {}
    with contextlib.suppress(OSError, ValueError):
        results = json.loads((out / "testresults.json").read_text())
    if log.exists():
        text = log.read_text(errors="replace")
    return OeTestResult(rc, results, text[-200_000:], time.monotonic() - t0)
