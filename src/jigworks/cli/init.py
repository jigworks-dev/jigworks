"""``jigworks init``: scaffold ``jigworks.yaml`` and a sample hardware test for a Zephyr app."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from jigworks.build.provenance import find_zephyr_sdk
from jigworks.cli import app

PLAN = """\
schema_version: "1"
name: {name}

defaults:
  toolchain: "{toolchain}"
  timeout: 10m

builds:
  - id: app
    source: {source}
    targets: [{board}, qemu_cortex_m3]

tests:
  - id: smoke
    build: app
    runner: jigworks
    entry: tests/hil/smoke.py:test
    variants:
      emu: {{ provider: qemu, target: qemu_cortex_m3 }}
      hw:
        provider: lab
        requires: {{ board: {board_name} }}

gates:
  - id: must-pass
    tests: [smoke]
    rule: passed

events:
  push:
    branches: [main]
  manual: {{}}
"""

SMOKE = '''\
"""Smoke test: the app boots on the board (or in QEMU) and prints its banner."""

from jigworks import Measurement, measures, phase, test, units


@phase(kind="setup")
def flash_and_boot(t):
    t.dut.power.cycle()
    t.dut.flash(t.artifact)
    t.dut.console.expect(r"\\*\\*\\* Booting Zephyr", timeout="10s")


@phase
@measures(Measurement("boot_to_ready").with_unit(units.SECOND).in_range(maximum="5s"))
def ready(t):
    t0 = t.clock()
    t.dut.console.expect(r"ready|Hello World", timeout="10s")
    t.measure("boot_to_ready", t.clock() - t0)


@phase(kind="teardown")
def power_off(t):
    t.dut.power.off()


test = test("smoke", phases=[flash_and_boot, ready, power_off])
'''

STATIONS = """\
# Lab inventory: owned by whoever runs the hardware. Projects never reference it.
lab: my-bench

stations:
  - id: {board_name}-a
    labels: {{ board: {board_name} }}
    devices:
      - role: dut
        target: {board}
        serial: "CHANGE-ME"          # probe serial number
        flash: {{ driver: west, runner: nrfutil }}
        console: {{ driver: serial, port: /dev/serial/by-id/CHANGE-ME, baud: 115200 }}
        power: {{ driver: none }}     # or {{ driver: uhubctl, hub: "1-1", port: 2 }}
"""


@app.command()
def init(
    path: Annotated[Path, typer.Argument(help="Repository root.")] = Path("."),
    board: Annotated[
        str, typer.Option("--board", "-b", help="Zephyr board target for hardware tests.")
    ] = "nrf52840dk/nrf52840",
    source: Annotated[
        str | None, typer.Option("--source", help="App directory relative to the root.")
    ] = None,
    force: Annotated[bool, typer.Option("--force", help="Overwrite existing files.")] = False,
) -> None:
    """Scaffold jigworks.yaml, a sample test and a lab inventory template."""
    root = path.resolve()
    if source is None:
        source = next(
            (
                c
                for c in (".", "app")
                if (root / c / "CMakeLists.txt").exists() and (root / c / "prj.conf").exists()
            ),
            "app",
        )
    sdk, _ = find_zephyr_sdk()
    files = {
        root / "jigworks.yaml": PLAN.format(
            name=root.name.lower().replace(" ", "-") or "app",
            toolchain=f"zephyr-sdk@{sdk or '0.17.4'}",
            source=source,
            board=board,
            board_name=board.split("/")[0],
        ),
        root / "tests" / "hil" / "smoke.py": SMOKE,
        root / "lab" / "stations.yaml": STATIONS.format(
            board=board, board_name=board.split("/")[0]
        ),
    }
    for p, text in files.items():
        if p.exists() and not force:
            typer.echo(f"exists, kept: {p.relative_to(root)}")
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        typer.echo(f"wrote {p.relative_to(root)}")
    typer.echo("next: edit lab/stations.yaml, then `jigworks check` and `jigworks lab check`")
