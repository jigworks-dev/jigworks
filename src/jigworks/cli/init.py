"""``jigworks init``: scaffold ``jigworks.yaml`` and a sample hardware test for a Zephyr app."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated

import typer

from jigworks.build.provenance import find_zephyr_sdk
from jigworks.cli import app
from jigworks.station.detect import Detection, board_family, detect, esp_chip, udev_rule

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

PLAN_IDF = """\
schema_version: "1"
name: {name}

defaults:
  toolchain: "{toolchain}"
  timeout: 10m

builds:
  - id: app
    system: esp-idf
    source: {source}
    targets: [{chip}]
{unit_build}
tests:
  - id: smoke
    build: app
    runner: jigworks
    entry: tests/hil/smoke.py:test
    variants:
      hw: {{ provider: lab }}       # any station whose chip is {chip}
{unit_test}
gates:
  - id: must-pass
    tests: [{gate_tests}]
    rule: passed

events:
  push:
    branches: [main]
  manual: {{}}
"""

PLAN_IDF_UNIT_BUILD = """
  - id: unit
    system: esp-idf
    source: {test_source}
    targets: [{chip}]
"""

PLAN_IDF_UNIT_TEST = """
  - id: unit
    build: unit
    runner: jigworks
    entry: tests/hil/unit.py:test
    variants:
      hw: { provider: lab }
"""

SMOKE_IDF = '''\
"""Smoke test: the app boots on the board and reaches app_main."""

from jigworks import Measurement, measures, phase, test, units


@phase(kind="setup")
def flash_and_boot(t):
    t.dut.flash(t.artifact)  # every image in flasher_args.json; esptool resets the chip after
    t.dut.console.expect(r"ESP-ROM:|ets ", timeout="10s")


@phase
@measures(Measurement("boot_to_ready").with_unit(units.SECOND).in_range(maximum="5s"))
def ready(t):
    t0 = t.clock()
    t.dut.console.expect(r"main_task: Calling app_main\\(\\)", timeout="10s")
    t.measure("boot_to_ready", t.clock() - t0)


test = test("smoke", phases=[flash_and_boot, ready])
'''

UNIT_IDF = '''\
"""The Unity tests in the test app ({test_source}/), run on the board."""

from jigworks import phase, test
from jigworks.testkit import unity


@phase(kind="setup")
def flash(t):
    t.dut.flash(t.artifact)


@phase
def unit_tests(t):
    unity.run(t, "*", timeout="60s")  # or a tag: "[mytag]"


test = test("unit", phases=[flash, unit_tests])
'''

STATIONS_HEAD = """\
# Lab inventory: owned by whoever runs the hardware. Projects never reference it.
# {how}
lab: my-bench

stations:
"""

STATION = """\
  - id: {sid}
    labels: {{ board: {board_name} }}
    devices:
      - role: dut
        target: {board}
{device}        power: {power}
"""

DEVICE = {
    "nrf": """\
        serial: "{serial}"            # J-Link serial number (nrfutil device list)
        flash: {{ driver: west, runner: nrfutil }}
        console: {{ driver: serial, port: {port}, baud: 115200 }}
""",
    # ESP32 DevKitC: flashing and the console share one UART; DTR/RTS drive the chip's reset
    # and boot pins, so the console opens with both released.
    "esp32": """\
        flash: {{ driver: esptool, port: {port}, chip: {chip} }}
        console: {{ driver: serial, port: {port}, baud: 115200, dtr: false, rts: false }}
""",
    "other": """\
        serial: "{serial}"            # probe serial number
        flash: {{ driver: west }}       # west's default runner for this board
        console: {{ driver: serial, port: {port}, baud: 115200 }}
""",
}


def is_idf_project(d: Path) -> bool:
    """An ESP-IDF project's CMakeLists.txt includes ESP-IDF's ``project.cmake``."""
    try:
        text = (d / "CMakeLists.txt").read_text(errors="replace")
    except OSError:
        return False
    return "tools/cmake/project.cmake" in text


def idf_chip(d: Path) -> str | None:
    """``CONFIG_IDF_TARGET`` from the project's ``sdkconfig.defaults``, if it sets one."""
    try:
        text = (d / "sdkconfig.defaults").read_text(errors="replace")
    except OSError:
        return None
    m = re.search(r'^CONFIG_IDF_TARGET="?([a-z0-9]+)"?', text, re.MULTILINE)
    return m.group(1) if m else None


NO_POWER = '{ driver: none }     # or { driver: uhubctl, hub: "1-1", port: 2 }'


def render_stations(board: str, det: Detection | None) -> tuple[str, list[str]]:
    """The inventory for ``board``: one station per detected board of its family, else a
    template to fill in. Returns the text and messages for the user."""
    board_name = board.split("/")[0]
    family = board_family(board)
    found = [p for p in (det.ports if det else []) if p.family == family]
    msgs: list[str] = []
    if not found:
        how = "Fill in the CHANGE-ME values (https://jigworks-dev.github.io/jigworks/bench-guide/#find-the-identifiers)."
        body = STATION.format(
            sid=f"{board_name}-a",
            board_name=board_name,
            board=board,
            device=DEVICE[family].format(
                serial="CHANGE-ME", port="/dev/serial/by-id/CHANGE-ME", chip=esp_chip(board)
            ),
            power=NO_POWER,
        )
        if det is not None:
            check = {
                "nrf": "`nrfutil device list` should list its J-Link",
                "esp32": "`ls /dev/serial/by-id/` should show its USB-UART",
            }.get(family, "`ls /dev/serial/by-id/` should show its console port")
            msgs.append(
                f"no {board_name} board found on USB: wrote a template to fill in. Is the board "
                f"plugged in and powered? ({check}.) Then run `jigworks init --force` to "
                "detect it again."
            )
        return STATIONS_HEAD.format(how=how) + body, msgs
    how = "Generated by `jigworks init` from the boards connected when it ran."
    body = ""
    for i, p in enumerate(found):
        switchable = det is not None and p.hub in det.switchable_hubs
        power = (
            f'{{ driver: uhubctl, hub: "{p.hub}", port: {p.hub_port} }}' if switchable else NO_POWER
        )
        body += STATION.format(
            sid=f"{board_name}-{chr(ord('a') + i)}",
            board_name=board_name,
            board=board,
            device=DEVICE[family].format(
                serial=p.serial or "CHANGE-ME", port=p.by_id, chip=esp_chip(board)
            ),
            power=power,
        )
        where = f"hub {p.hub} port {p.hub_port}" if switchable else "no switchable hub port"
        msgs.append(
            f"found {board_name}-{chr(ord('a') + i)}: {p.product or p.vendor} {p.serial or ''} ({where})"
        )
    return STATIONS_HEAD.format(how=how) + body, msgs


@app.command()
def init(
    path: Annotated[Path, typer.Argument(help="Repository root.")] = Path("."),
    board: Annotated[
        str | None,
        typer.Option(
            "--board",
            "-b",
            help="Zephyr board target of the stations (default nrf52840dk/nrf52840, or the "
            "chip's DevKitC for ESP-IDF).",
        ),
    ] = None,
    chip: Annotated[
        str | None,
        typer.Option("--chip", help="ESP-IDF projects: the chip to build for (e.g. esp32s3)."),
    ] = None,
    source: Annotated[
        str | None, typer.Option("--source", help="App directory relative to the root.")
    ] = None,
    force: Annotated[bool, typer.Option("--force", help="Overwrite existing files.")] = False,
    detect_boards: Annotated[
        bool,
        typer.Option(
            "--detect/--no-detect",
            help="Fill lab/stations.yaml from the boards connected now (Linux).",
        ),
    ] = True,
) -> None:
    """Scaffold jigworks.yaml, a sample test and a lab inventory template, for a Zephyr or an
    ESP-IDF project."""
    root = path.resolve()
    idf_source = next((c for c in (source or ".", "app") if is_idf_project(root / c)), None)
    if idf_source is not None and (source is None or source == idf_source):
        _init_esp_idf(root, idf_source, board, chip, force, detect_boards)
        return
    board = board or "nrf52840dk/nrf52840"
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
    det = detect() if detect_boards and Path("/sys/class/tty").is_dir() else None
    stations, found_msgs = render_stations(board, det)
    files = {
        root / "jigworks.yaml": PLAN.format(
            name=root.name.lower().replace(" ", "-") or "app",
            toolchain=f"zephyr-sdk@{sdk or '0.17.4'}",
            source=source,
            board=board,
            board_name=board.split("/")[0],
        ),
        root / "tests" / "hil" / "smoke.py": SMOKE,
        root / "lab" / "stations.yaml": stations,
    }
    _write_and_report(root, files, force, found_msgs, det)


def _write_and_report(
    root: Path,
    files: dict[Path, str],
    force: bool,
    found_msgs: list[str],
    det: Detection | None,
) -> None:
    for p, text in files.items():
        if p.exists() and not force:
            typer.echo(f"exists, kept: {p.relative_to(root)} (--force overwrites it)")
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        typer.echo(f"wrote {p.relative_to(root)}")
    for m in found_msgs:
        typer.echo(m)
    if det is not None:
        for n in det.notes:
            typer.echo(f"note: {n}")
        if det.ports_off:
            ports = ", ".join(f"{h} port {p}" for h, p in det.ports_off)
            typer.echo(
                f"note: hub ports switched off ({ports}); boards on them aren't visible. "
                "Switch them on (`uhubctl -a on -l <hub> -p <port>`, or write 0 to the port's "
                "sysfs 'disable' file) and run init again with --force."
            )
        if det.unwritable_disable:
            typer.echo(
                "note: to switch hub ports without root, Linux needs the ports' sysfs 'disable' "
                "files writable (otherwise it powers a port straight back on). Install this rule, "
                "then `sudo udevadm control --reload && sudo udevadm trigger` and replug the hub:"
            )
            typer.echo(udev_rule(det.unwritable_disable))
    typer.echo("next: check lab/stations.yaml, then `jigworks check` and `jigworks lab check`")


def _init_esp_idf(
    root: Path,
    source: str,
    board: str | None,
    chip: str | None,
    force: bool,
    detect_boards: bool,
) -> None:
    from jigworks.build.systems import idf_path, idf_version

    chip = chip or idf_chip(root / source) or (esp_chip(board) if board else "esp32c3")
    board = board or f"{chip}_devkitc/{chip}"
    found = idf_path()
    version = idf_version(found) if found else None
    release = ".".join(version.split(".")[:2]) if version else "6.1"
    test_source = "test" if source == "." else f"{source}/test"
    has_unit = is_idf_project(root / test_source)
    det = detect() if detect_boards and Path("/sys/class/tty").is_dir() else None
    stations, found_msgs = render_stations(board, det)
    files = {
        root / "jigworks.yaml": PLAN_IDF.format(
            name=root.name.lower().replace(" ", "-") or "app",
            toolchain=f"esp-idf@v{release}",
            source=source,
            chip=chip,
            unit_build=PLAN_IDF_UNIT_BUILD.format(test_source=test_source, chip=chip)
            if has_unit
            else "",
            unit_test=PLAN_IDF_UNIT_TEST if has_unit else "",
            gate_tests="smoke, unit" if has_unit else "smoke",
        ),
        root / "tests" / "hil" / "smoke.py": SMOKE_IDF,
        root / "lab" / "stations.yaml": stations,
    }
    if has_unit:
        files[root / "tests" / "hil" / "unit.py"] = UNIT_IDF.format(test_source=test_source)
    typer.echo(
        f"ESP-IDF project ({source}) for {chip}"
        + (f", ESP-IDF {version} at {found}" if found else ", no ESP-IDF found (set IDF_PATH)")
        + (f"; Unity test app in {test_source}/" if has_unit else "")
    )
    _write_and_report(root, files, force, found_msgs, det)
