"""Real ``west build`` + QEMU provider + Twister on native_sim against Zephyr's own samples.

Needs a west workspace (``ZEPHYR_BASE``), the Zephyr SDK and QEMU. Run with ``pytest -m e2e_qemu``.
"""

from __future__ import annotations

import os
import shutil
import textwrap
from pathlib import Path

import pytest

from jigworks.home import Home
from jigworks.plan.compile import Filters
from jigworks.sched.engine import Engine, RunRequest

pytestmark = [
    pytest.mark.e2e_qemu,
    pytest.mark.timeout(1800),
    pytest.mark.skipif(
        not os.environ.get("ZEPHYR_BASE") or shutil.which("west") is None,
        reason="needs ZEPHYR_BASE and west",
    ),
]

SMOKE = """\
from jigworks import Measurement, measures, phase, test, units

@phase(kind="setup")
def boot(t):
    t.dut.power.cycle()
    t.dut.flash(t.artifact)
    t.dut.console.expect(r"\\*\\*\\* Booting Zephyr", timeout="30s")

@phase
@measures(Measurement("hello_delay").with_unit(units.MILLISECOND).in_range(maximum="10s"))
def hello(t):
    t0 = t.clock()
    t.dut.console.expect("Hello World", timeout="30s")
    t.measure("hello_delay", t.clock() - t0)

@phase(kind="teardown")
def off(t):
    t.dut.power.off()

test = test("hello", [boot, hello, off])
"""


def test_qemu_hello_world(tmp_path: Path):
    zephyr = Path(os.environ["ZEPHYR_BASE"])
    proj = tmp_path / "proj"
    (proj / "tests").mkdir(parents=True)
    (proj / "tests" / "hello.py").write_text(SMOKE)
    (proj / "jigworks.yaml").write_text(
        textwrap.dedent(
            f"""\
            schema_version: "1"
            name: e2e
            defaults:
              timeout: 15m
            builds:
              - id: hello
                source: {zephyr / "samples" / "hello_world"}
                targets: [qemu_cortex_m3]
            tests:
              - id: hello
                build: hello
                entry: tests/hello.py:test
                variants:
                  emu: {{ provider: qemu }}
              - id: unit
                runner: twister
                args: ["-T", "{zephyr / "tests" / "kernel" / "semaphore" / "semaphore"}"]
                variants:
                  host: {{ provider: native_sim, target: native_sim }}
            """
        )
    )
    engine = Engine(Home.resolve(tmp_path / "home"))
    prepared = engine.prepare(RunRequest(plan_root=proj, filters=Filters()))
    record = engine.execute(prepared)
    if record.outcome != "passed":
        # print what the jobs saw: this test runs in CI, where the results tree is gone afterwards
        for log in sorted((tmp_path / "home" / "results").rglob("attempts/*/attachments/*.log")):
            print(f"===== {log.relative_to(tmp_path)}")
            print("\n".join(log.read_text(errors="replace").splitlines()[-80:]))
        for rec in sorted((tmp_path / "home" / "results").rglob("record.json")):
            print(f"===== {rec.relative_to(tmp_path)}\n{rec.read_text()[:3000]}")
    assert record.outcome == "passed", [(j.key, j.status, j.reason) for j in record.jobs]
