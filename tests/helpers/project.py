"""Build a throwaway project that exercises every POC path without Zephyr or hardware."""

from __future__ import annotations

import sys
import textwrap
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

FAKE_BUILD = f"""\
import os, sys
from pathlib import Path
sys.path.insert(0, {str(REPO)!r})
from tests.helpers.elf import write_elf
out = Path(os.environ["JIGWORKS_BUILD_DIR"]) / "zephyr"
out.mkdir(parents=True, exist_ok=True)
extra = int(os.environ.get("FAKE_ROM_EXTRA", "0"))
write_elf(out / "zephyr.elf", text=1000 + extra)
(out / "zephyr.hex").write_text(":00000001FF\\n")
(out / "zephyr.bin").write_bytes(b"\\0" * 16)
print("Memory region         Used Size  Region Size  %age Used")
print(f"           FLASH:       {{19876 + extra}} B         1 MB      1.90%")
print("             RAM:        4432 B       256 KB      1.69%")
sys.exit(int(os.environ.get("FAKE_BUILD_RC", "0")))
"""

FAKE_QEMU = """\
import sys
kernel = sys.argv[sys.argv.index("-kernel") + 1] if "-kernel" in sys.argv else "?"
print("*** Booting Zephyr OS build fake-qemu ***", flush=True)
print("app ready", flush=True)
for line in sys.stdin:
    if "ping" in line:
        print("pong", flush=True)
"""

SMOKE = """\
import time
from jigworks import Measurement, measures, phase, test, units


@phase(kind="setup")
def flash_and_boot(t):
    t.dut.power.cycle()
    t.dut.flash(t.artifact)
    t.dut.console.expect(r"\\*\\*\\* Booting Zephyr", timeout="5s")


@phase
@measures(Measurement("boot_to_ready").with_unit(units.MILLISECOND).in_range(maximum="5s"))
def ready(t):
    t0 = t.clock()
    t.dut.console.expect("app ready", timeout="5s")
    t.measure("boot_to_ready", t.clock() - t0)


@phase
def ping(t):
    t.dut.console.send("ping\\n")
    t.dut.console.expect("pong", timeout="5s")


@phase
def maybe_hang(t):
    import os, signal
    from pathlib import Path
    if os.environ.get("FAKE_HANG"):
        time.sleep(60)
    marker = os.environ.get("FAKE_DIE_ONCE")
    if marker and not Path(marker).exists():
        Path(marker).touch()
        os.kill(os.getpid(), signal.SIGKILL)


@phase(kind="teardown")
def power_off(t):
    t.attach("teardown.txt", "teardown ran")
    t.dut.power.off()


test = test("smoke", phases=[flash_and_boot, ready, ping, maybe_hang, power_off])
"""

UNIT = """\
import os
from pathlib import Path
out = Path(os.environ["JIGWORKS_OUT"])
fail = os.environ.get("FAKE_UNIT_FAIL")
(out / "junit.xml").write_text(f'''<testsuite name="kernel"><testcase name="sem"/><testcase name="mutex">{'<failure message="boom"/>' if fail else ''}</testcase></testsuite>''')
"""


def plan_text(py: str, extra_tests: str = "", gates: str = "", events: str = "") -> str:
    return (
        textwrap.dedent(
            f"""\
        schema_version: "1"
        name: demo
        defaults:
          timeout: 60s
        builds:
          - id: app
            source: .
            targets: [nrf52840dk/nrf52840, qemu_cortex_m3]
            command: "{py} fake_build.py"
        tests:
          - id: unit
            runner: command
            args: ["{py}", "unit.py"]
            variants:
              host: {{ provider: native_sim, target: native_sim }}
          - id: smoke
            build: app
            entry: tests/smoke.py:test
            timeout: 30s
            variants:
              emu: {{ provider: qemu }}
              hw: {{ provider: lab, requires: {{ board: nrf52840dk }} }}
        """
        )
        + extra_tests
        + gates
        + events
    )


def make_project(root: Path, **kw: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    py = sys.executable
    (root / "fake_build.py").write_text(FAKE_BUILD)
    (root / "fake_qemu.py").write_text(FAKE_QEMU)
    (root / "unit.py").write_text(UNIT)
    (root / "tests").mkdir(exist_ok=True)
    (root / "tests" / "smoke.py").write_text(SMOKE)
    (root / "jigworks.yaml").write_text(plan_text(py, **kw))
    qemu = root / "qemu-system-fake"
    qemu.write_text(f'#!/bin/sh\nexec {py} {root / "fake_qemu.py"} "$@"\n')
    qemu.chmod(0o755)
    return root
