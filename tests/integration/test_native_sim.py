"""The test kit on native_sim: two nodes of a topology as two processes, each from its own build,
addressed by role, with the attempt's seed, cleaned up after (Phase 2b M3).

The builds are fakes that write a script as ``zephyr/zephyr.exe``: it answers like a Zephyr app
on its UART (stdin/stdout, as ``-uart_stdinout`` gives the real one)."""

from __future__ import annotations

import sys

from jigworks.plan.compile import Filters
from jigworks.sched.repro import job_seed, request_body
from tests.integration.test_run import records, run

FAKE_EXE = """\
#!{py}
import sys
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
    for role in ("client", "server"):
        node = t.node(role)
        node.flash(node.image)
        node.power.on()
        node.console.expect(r"\\*\\*\\* Booting Zephyr", timeout="5s")
        node.console.expect(rf"{role} ready seed={t.seed}", timeout="5s")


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
