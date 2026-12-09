"""The test kit on native_sim: two nodes of a topology as two processes, each from its own build,
addressed by role, with the attempt's seed, cleaned up after (Phase 2b M3).

The builds are fakes that write a script as ``zephyr/zephyr.exe``: it answers like a Zephyr app
on its UART (stdin/stdout, as ``-uart_stdinout`` gives the real one)."""

from __future__ import annotations

import sys

import pytest

from jigworks.plan.compile import Filters
from jigworks.sched.repro import job_seed, request_body
from tests.integration.test_run import records, run

# native_sim and bsim run on a Linux host only (Jigworks refuses them elsewhere); these drive
# fake simulators through the real providers, so they run where the providers can.
pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="native_sim and bsim need a Linux host"
)

FAKE_EXE = """\
#!{py}
import sys

import pytest
args = sys.argv[1:]
if args == ["--help"]:
    print("[-h] [--help] [-uart_stdinout] [-seed=<r_seed>]")
    sys.exit(0)
assert "-uart_stdinout" in args, args
seed = next((a.split("=", 1)[1] for a in args if a.startswith("-seed=")), "none")
name = {name!r}
print("*** Booting Zephyr OS build v4.2.0 ***", flush=True)
print(f"{{name}} ready seed={{seed}}", flush=True)
for line in sys.stdin:
    if line.strip() == "ping":
        print(f"{{name}} pong", flush=True)
"""

BUILD = """\
import os, sys
from pathlib import Path
out = Path(os.environ["JIGWORKS_BUILD_DIR"]) / "zephyr"
out.mkdir(parents=True, exist_ok=True)
exe = out / "zephyr.exe"
exe.write_text(open(sys.argv[2]).read())
exe.chmod(0o755)
(out / "zephyr.elf").write_bytes(b"\\x7fELF")
"""

TEST = """\
from jigworks import phase, test


@phase(kind="setup")
def start(t):
    for i, role in enumerate(("client", "server")):
        node = t.node(role)
        node.flash(node.image)
        node.power.on()
        node.console.expect(r"\\*\\*\\* Booting Zephyr", timeout="5s")
        node.console.expect(rf"{role} ready seed={t.seed + i}", timeout="5s")


@phase
def ping(t):
    for role in ("client", "server"):
        t.node(role).console.send("ping\\n")
        t.node(role).console.expect(f"{role} pong", timeout="5s")


test = test("pair", phases=[start, ping])
"""


def _project(project):
    py = sys.executable
    for name in ("client", "server"):
        (project / f"{name}.exe.in").write_text(FAKE_EXE.format(py=py, name=name))
    (project / "sim_build.py").write_text(BUILD)
    (project / "tests" / "pair.py").write_text(TEST)
    plan = (project / "jigworks.yaml").read_text()
    builds = (
        "  - id: client\n"
        "    targets: [native_sim]\n"
        f'    command: "{py} sim_build.py client client.exe.in"\n'
        "  - id: server\n"
        "    targets: [native_sim]\n"
        f'    command: "{py} sim_build.py server server.exe.in"\n'
        "topologies:\n"
        "  pair:\n"
        "    nodes:\n"
        "      - { role: client, build: client }\n"
        "      - { role: server, build: server }\n"
    )
    plan = plan.replace("tests:\n", builds + "tests:\n", 1) + (
        "  - id: pair\n"
        "    topology: pair\n"
        "    entry: tests/pair.py:test\n"
        "    timeout: 30s\n"
        "    variants:\n"
        "      sim: { provider: native_sim }\n"
    )
    (project / "jigworks.yaml").write_text(plan)


def test_two_native_sim_nodes(project, home, fake_lab):
    _project(project)
    record, _, _ = run(project, home, fake_lab, filters=Filters(tests=["pair"]))
    by_key = {j.key: (j.status, j.reason) for j in record.jobs}
    assert by_key["test:pair:sim:native_sim"] == ("passed", None), by_key
    (rec,) = [r for r in records(home, record.run_id) if r.test_id == "demo/pair"]
    assert rec.provider == "native_sim" and rec.seed is not None and rec.seed > 0
    assert rec.environment["topology"] == "pair"
    assert {"attachments/console-client.log", "attachments/console-server.log"} <= set(
        rec.attachments
    )
    assert not any(d.code == "sim_cleanup_failed" for d in rec.diagnoses)
    # repro replays the same seed
    tree_job = next(j for j in record.jobs if j.key == "test:pair:sim:native_sim")
    from jigworks.records.writer import ResultsTree

    seed = job_seed(ResultsTree(home.results), record.run_id, tree_job.job_id)
    assert seed == rec.seed
    record.repo, record.commit = "https://example.invalid/demo.git", "0" * 40
    assert request_body(record, tree_job, by="me", seed=seed)["seed"] == rec.seed
    rerun, _, _ = run(project, home, fake_lab, filters=Filters(tests=["pair"]), seed=rec.seed)
    (again,) = [r for r in records(home, rerun.run_id) if r.test_id == "demo/pair"]
    assert again.seed == rec.seed and again.status == "passed"


# ---------------------------------------------------------------------- the ip medium (Linux)

NET_EXE = """\
#!{py}
import os, sys
args = sys.argv[1:]
if args == ["--help"]:
    print("[-h] [--help] [-uart_stdinout] [-seed=<r_seed>] [-eth-if=<name>] [-mac-addr=<mac>]")
    print("[-ipv4-addr=<ipv4>] [-ipv4-nm=<nm>]")
    sys.exit(0)
opts = dict(a.split("=", 1) for a in args if "=" in a)
tap = opts["-eth-if"]
import subprocess  # /sys shows the host's interfaces; ip asks the node's own namespace
present = subprocess.run(["ip", "link", "show", "dev", tap], capture_output=True).returncode == 0
print("*** Booting Zephyr OS build v4.2.0 ***", flush=True)
print(f"{name} on {{tap}} {{opts['-ipv4-addr']}} {{opts['-mac-addr']}} tap={{present}}", flush=True)
for line in sys.stdin:
    pass
"""

NET_TEST = """\
from jigworks import phase, test


@phase(kind="setup")
def start(t):
    for i, role in enumerate(("client", "server")):
        node = t.node(role)
        node.flash(node.image)
        node.power.on()
        addr = t.network.address(role)
        assert addr == f"192.0.2.{i + 1}", addr
        node.console.expect(rf"{role} on jw-{i} {addr} 02:4a:57:00:00:0{i + 1} tap=True", timeout="5s")


@phase
def impaired(t):
    out = t.network.run(["tc", "qdisc", "show", "dev", "jw-1"]).stdout
    assert "netem" in out and "delay 80ms" in out and "loss 2%" in out, out
    ping = t.network.run(["ip", "-brief", "addr", "show", "jw0"]).stdout
    assert t.network.host_address in ping, ping


test = test("net", phases=[start, impaired])
"""


@pytest.fixture
def sim_network(tmp_path):
    """Skip unless this host can build a simulated network (Linux, user namespaces)."""
    if sys.platform != "linux":
        pytest.skip("simulated networks need Linux")
    from jigworks.station.drivers.base import ActionLog
    from jigworks.station.network import NetworkError, SimNetwork

    net = SimNetwork(tmp_path / "probe", ActionLog())
    try:
        net.start()
    except NetworkError as e:
        pytest.skip(f"no user namespaces here: {e}")
    finally:
        net.stop()


def test_two_nodes_on_an_ip_medium(project, home, fake_lab, sim_network):
    _project(project)
    py = sys.executable
    for name in ("client", "server"):
        (project / f"{name}.exe.in").write_text(NET_EXE.format(py=py, name=name))
    (project / "tests" / "net.py").write_text(NET_TEST)
    plan = (project / "jigworks.yaml").read_text().replace(
        "      - { role: server, build: server }\n",
        "      - { role: server, build: server }\n"
        "    medium:\n"
        "      kind: ip\n"
        "      impairments:\n"
        '        - { link: client-server, delay: 80ms, loss: "2%" }\n',
        1,
    ) + (
        "  - id: net\n"
        "    topology: pair\n"
        "    entry: tests/net.py:test\n"
        "    timeout: 30s\n"
        "    variants:\n"
        "      sim: { provider: native_sim }\n"
    )
    (project / "jigworks.yaml").write_text(plan)
    record, _, _ = run(project, home, fake_lab, filters=Filters(tests=["net"]))
    by_key = {j.key: (j.status, j.reason) for j in record.jobs}
    recs = [r for r in records(home, record.run_id) if r.test_id == "demo/net"]
    assert by_key["test:net:sim:native_sim"] == ("passed", None), [
        (r.status, r.message, [(d.code, d.message) for d in r.diagnoses]) for r in recs
    ]
    assert len(recs) == 1 and recs[0].environment["medium"]["kind"] == "ip"
