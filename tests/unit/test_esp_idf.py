"""ESP-IDF builds (Phase 2b M1): the build system, flashing its images, chip matching, plan
checks. A fake ESP-IDF tree stands in for a real install, so these run anywhere."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from jigworks.build import systems
from jigworks.build.artifacts import ArtifactStore
from jigworks.build.provenance import check_toolchain
from jigworks.build.runner import BuildContext, run_build
from jigworks.plan.check import check_plan
from jigworks.plan.loader import load_plan
from jigworks.plan.models import Build, Plan
from jigworks.station.drivers.base import DriverError, ExecResult, FlashImage
from jigworks.station.drivers.esptool import EsptoolFlash
from jigworks.station.inventory import Station

ROOT = str(Path(__file__).parents[2])

# A fake idf.py: writes what `idf.py build` leaves in the build dir.
FAKE_IDF_PY = """\
import json, sys
from pathlib import Path
sys.path.insert(0, {root!r})
from tests.helpers.elf import write_elf
args = sys.argv[1:]
out = Path(args[args.index("-B") + 1])
target = next(a for a in args if a.startswith("-DIDF_TARGET=")).split("=", 1)[1]
(out / "bootloader").mkdir(parents=True, exist_ok=True)
(out / "partition_table").mkdir(exist_ok=True)
(out / "bootloader" / "bootloader.bin").write_bytes(b"B" * 16)
(out / "partition_table" / "partition-table.bin").write_bytes(b"P" * 16)
(out / "app.bin").write_bytes(b"A" * 64)
(out / "sdkconfig").write_text("CONFIG_IDF_TARGET=" + repr(target) + "\\n")
write_elf(out / "app.elf")
(out / "flasher_args.json").write_text(json.dumps({{
    "flash_settings": {{"flash_mode": "dio", "flash_size": "2MB", "flash_freq": "80m"}},
    "flash_files": {{"0x10000": "app.bin", "0x0": "bootloader/bootloader.bin",
                    "0x8000": "partition_table/partition-table.bin"}},
    "extra_esptool_args": {{"chip": target}},
}}))
print("built for", target, "with", " ".join(args))
"""

# A fake idf_tools.py: `export --format key-value` puts the fake idf.py on PATH.
FAKE_IDF_TOOLS = """\
import sys
from pathlib import Path
tools = Path(__file__).parent
print("IDF_PYTHON_ENV_PATH=" + str(Path(sys.executable).parent.parent))
print("PATH=" + str(tools / "bin") + ":$PATH")
print("IDF_DEACTIVATE_FILE_PATH=/tmp/x")
"""


@pytest.fixture
def fake_idf(tmp_path, monkeypatch) -> Iterator[Path]:
    root = tmp_path / "esp-idf"
    tools = root / "tools"
    (tools / "cmake").mkdir(parents=True)
    (tools / "bin").mkdir()
    (tools / "idf.py").write_text("# the real one isn't run\n")
    (tools / "cmake" / "version.cmake").write_text(
        "set(IDF_VERSION_MAJOR 6)\nset(IDF_VERSION_MINOR 1)\nset(IDF_VERSION_PATCH 1)\n"
    )
    (tools / "idf_tools.py").write_text(FAKE_IDF_TOOLS)
    idf_py = tools / "bin" / "idf.py"
    idf_py.write_text(f"#!{sys.executable}\n" + FAKE_IDF_PY.format(root=ROOT))
    idf_py.chmod(0o755)
    espressif = tmp_path / "espressif"
    env_bin = espressif / "python_env" / "idf6.1_py3.99_env" / "bin"
    env_bin.mkdir(parents=True)
    (env_bin / "python").symlink_to(sys.executable)
    monkeypatch.setenv("IDF_PATH", str(root))
    monkeypatch.setenv("IDF_TOOLS_PATH", str(espressif))
    monkeypatch.delenv("IDF_PYTHON_ENV_PATH", raising=False)
    systems.idf_environment.cache_clear()
    yield root
    systems.idf_environment.cache_clear()


def test_finds_esp_idf_its_version_and_environment(fake_idf, tmp_path):
    assert systems.idf_path() == fake_idf
    assert systems.idf_version(fake_idf) == "6.1.1"
    py = systems.idf_python(fake_idf)
    assert py is not None and py.parent.parent.name == "idf6.1_py3.99_env"
    env = systems.EspIdf().environment({"PATH": "/usr/bin"})
    assert env["PATH"] == f"{fake_idf / 'tools' / 'bin'}:/usr/bin"
    assert env["IDF_PATH"] == str(fake_idf)
    assert "IDF_DEACTIVATE_FILE_PATH" not in env  # a temp file of export.sh's, not ours
    assert systems.EspIdf().preflight(tmp_path) is None
    assert systems.EspIdf().tool_versions() == {"esp-idf": "6.1.1"}


def test_no_esp_idf_is_a_clear_preflight_error(tmp_path, monkeypatch):
    monkeypatch.setenv("IDF_PATH", str(tmp_path / "nowhere"))
    monkeypatch.setenv("HOME", str(tmp_path))
    problem = systems.EspIdf().preflight(tmp_path)
    assert problem is not None and "IDF_PATH" in problem


def test_esp_idf_toolchain_pins_a_release_or_a_patch():
    have = {"esp-idf": "6.1.1"}
    assert check_toolchain("esp-idf@v6.1", have).ok
    assert check_toolchain("esp-idf@v6.1.1", have).ok
    assert check_toolchain("esp-idf@6.1.1", have).ok
    bad = check_toolchain("esp-idf@v6.2", have)
    assert not bad.ok and "6.1.1 is installed" in bad.message
    assert not check_toolchain("esp-idf@v6.1", {}).ok
    assert check_toolchain("zephyr-sdk@0.17.4", {"zephyr-sdk": "0.17.4"}).ok  # unchanged
    assert "esp-idf@" in check_toolchain("nope@1", {}).message


def test_idf_command_keeps_sdkconfig_out_of_the_project(tmp_path):
    b = Build(id="app", system="esp-idf", targets=["esp32c3"], extra_args=["-DFOO=1"])
    argv = systems.EspIdf().command(b, "esp32c3", tmp_path / "b", tmp_path / "src")
    assert argv[0] == "idf.py" and argv[-1] == "build"
    assert "-DIDF_TARGET=esp32c3" in argv and "-DFOO=1" in argv
    assert f"-DSDKCONFIG={tmp_path / 'b' / 'sdkconfig'}" in argv


def test_ram_is_the_chips_ram_regions_not_flash():
    layout = [
        {"name": "Flash Code", "total": 0, "used": 61014},
        {"name": "DRAM", "total": 321296, "used": 46688},
        {"name": "Flash Data", "total": 0, "used": 25076},
        {"name": "RTC SLOW", "total": 8192, "used": 60},
    ]
    assert systems._sum_ram(layout) == 46748


def test_an_esp_idf_build_stores_every_image_and_its_provenance(fake_idf, tmp_path):
    src = tmp_path / "proj"
    src.mkdir()
    (src / "dependencies.lock").write_text("version: 2.0.0\n")
    build = Build(id="app", system="esp-idf", source="proj", targets=["esp32c3"])
    plan = Plan(schema_version="1", name="demo", builds=[build])
    ctx = BuildContext(
        plan=plan,
        plan_root=tmp_path,
        store=ArtifactStore(tmp_path / "artifacts"),
        work=tmp_path / "work",
        run_id="r_1",
        job_id="j_1",
        attempt=1,
        attempt_dir=tmp_path / "attempt",
        environment={},
        timeout_s=60,
    )
    rec = run_build(ctx, build, "esp32c3")
    log = (ctx.attempt_dir / "attachments" / "build.log").read_text()
    assert rec.status == "passed", (rec.message, log)
    assert rec.runner == "idf.py"
    assert set(rec.artifacts) == {
        "flasher_args.json",
        "app.bin",
        "app.elf",
        "bootloader/bootloader.bin",
        "partition_table/partition-table.bin",
        "sdkconfig",
        "dependencies.lock",
    }
    assert "built for esp32c3" in log
    rom = rec.measurement("build", "rom_bytes")
    assert rom is not None and rom.value  # no map file here: from the ELF
    assert not (src / "sdkconfig").exists()


# --- flashing -----------------------------------------------------------------------------------


class Recorder:
    def __init__(self):
        self.calls: list[list[str]] = []

    def __call__(self, argv, timeout=None, **_):
        self.calls.append(list(argv))
        return ExecResult(0, "")


def idf_image(tmp_path: Path, chip: str = "esp32c3") -> FlashImage:
    files = {
        "app.bin": tmp_path / "app.bin",
        "bootloader/bootloader.bin": tmp_path / "bootloader.bin",
        "partition_table/partition-table.bin": tmp_path / "pt.bin",
        "flasher_args.json": tmp_path / "flasher_args.json",
    }
    files["flasher_args.json"].write_text(
        json.dumps(
            {
                "flash_settings": {"flash_mode": "dio", "flash_size": "2MB", "flash_freq": "80m"},
                "flash_files": {
                    "0x10000": "app.bin",
                    "0x0": "bootloader/bootloader.bin",
                    "0x8000": "partition_table/partition-table.bin",
                },
                "extra_esptool_args": {"chip": chip},
            }
        )
    )
    return FlashImage("sha256:x", files)


def test_esptool_writes_each_image_at_its_offset(tmp_path):
    rec = Recorder()
    EsptoolFlash(port="/dev/ttyUSB0", exec_=rec).flash(idf_image(tmp_path))
    argv = rec.calls[0]
    assert argv[argv.index("--chip") + 1] == "esp32c3"  # "auto" takes the image's chip
    tail = argv[argv.index("write_flash") + 1 :]
    assert tail == [
        "--flash_mode",
        "dio",
        "--flash_size",
        "2MB",
        "--flash_freq",
        "80m",
        "0x0",
        str(tmp_path / "bootloader.bin"),
        "0x8000",
        str(tmp_path / "pt.bin"),
        "0x10000",
        str(tmp_path / "app.bin"),
    ]


def test_esptool_refuses_an_image_for_another_chip(tmp_path):
    drv = EsptoolFlash(port="/dev/ttyUSB0", chip="esp32s3", exec_=Recorder())
    with pytest.raises(DriverError, match="for esp32c3 but this station's chip is esp32s3"):
        drv.flash(idf_image(tmp_path))


def test_esptool_names_a_missing_image(tmp_path):
    image = idf_image(tmp_path)
    del image.files["partition_table/partition-table.bin"]
    with pytest.raises(DriverError, match=r"partition-table\.bin"):
        EsptoolFlash(port="/dev/ttyUSB0", exec_=Recorder()).flash(image)


# --- matching and plan checks --------------------------------------------------------------------


def test_a_station_runs_its_chip_and_its_board():
    st = Station.model_validate(
        {
            "id": "c3",
            "devices": [
                {
                    "target": "esp32c3_devkitc/esp32c3",
                    "flash": {"driver": "esptool", "port": "/dev/ttyUSB0", "chip": "esp32c3"},
                }
            ],
        }
    )
    d = st.devices[0]
    assert st.runs(d, "esp32c3")  # an ESP-IDF build
    assert st.runs(d, "esp32c3_devkitc/esp32c3")  # a Zephyr build
    assert not st.runs(d, "esp32s3")
    assert st.device_labels(d)["chip"] == "esp32c3"
    # a chip label wins over the driver setting; "auto" says nothing
    d2 = d.model_copy(
        update={"labels": {"chip": "esp32c6"}, "flash": d.flash.model_copy(update={"chip": "auto"})}  # type: ignore[union-attr]
    )
    assert st.runs(d2, "esp32c6") and not st.runs(d2, "esp32c3")


PLAN = """\
schema_version: "1"
name: idf
defaults: {{ toolchain: "esp-idf@v6.1" }}
builds:
  - id: app
    system: esp-idf
    targets: [{targets}]
{extra}
events:
  manual: {{}}
"""


def check(tmp_path, targets="esp32c3", extra=""):
    (tmp_path / "jigworks.yaml").write_text(PLAN.format(targets=targets, extra=extra))
    lp = load_plan(tmp_path / "jigworks.yaml")
    check_plan(lp)
    return [d.code for d in lp.diagnostics]


def test_check_accepts_esp_idf_and_flags_zephyr_only_fields(tmp_path):
    assert check(tmp_path) == []
    assert check(tmp_path, "esp32c3_devkitc") == ["esp_idf_target"]
    assert check(tmp_path, extra="    snippets: [usb]") == ["esp_idf_snippets"]


def test_esp_idf_builds_need_targets():
    with pytest.raises(ValueError, match="esp-idf build needs at least one target"):
        Build(id="app", system="esp-idf")


if os.name == "nt":  # pragma: no cover
    pytestmark = pytest.mark.skip("the fake ESP-IDF is a POSIX tree")


# --- init ---------------------------------------------------------------------------------------

IDF_CMAKE = (
    "cmake_minimum_required(VERSION 3.22)\n"
    "include($ENV{IDF_PATH}/tools/cmake/project.cmake)\nproject(x)\n"
)


def test_init_scaffolds_an_esp_idf_project(fake_idf, tmp_path):
    from jigworks.cli.init import init
    from jigworks.plan.compile import compile_plan
    from jigworks.station.inventory import Inventory

    root = tmp_path / "proj"
    (root / "test").mkdir(parents=True)
    (root / "CMakeLists.txt").write_text(IDF_CMAKE)
    (root / "test" / "CMakeLists.txt").write_text(IDF_CMAKE)
    (root / "sdkconfig.defaults").write_text('CONFIG_IDF_TARGET="esp32s3"\n')
    init(root, detect_boards=False)
    lp = load_plan(root / "jigworks.yaml")
    plan = lp.plan
    assert plan is not None
    assert plan.defaults.toolchain == "esp-idf@v6.1"
    assert [(b.id, b.system, b.source, b.targets) for b in plan.builds] == [
        ("app", "esp-idf", ".", ["esp32s3"]),
        ("unit", "esp-idf", "test", ["esp32s3"]),
    ]
    assert (root / "tests" / "hil" / "unit.py").exists()
    inv = Inventory.load(root / "lab")
    check_plan(lp, inv)
    assert [d.code for d in lp.diagnostics] == []
    graph = compile_plan(plan, "manual", inv)
    assert sorted(j.key for j in graph.jobs if j.kind == "test") == [
        "test:smoke:hw:esp32s3",
        "test:unit:hw:esp32s3",
    ]
    assert inv.stations[0].device().target == "esp32s3_devkitc/esp32s3"


def test_init_still_scaffolds_zephyr_by_default(tmp_path):
    from jigworks.cli.init import init

    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "CMakeLists.txt").write_text("find_package(Zephyr)\n")
    (tmp_path / "app" / "prj.conf").write_text("")
    init(tmp_path, detect_boards=False)
    lp = load_plan(tmp_path / "jigworks.yaml")
    assert lp.plan is not None
    assert [(b.system, b.targets) for b in lp.plan.builds] == [
        ("zephyr", ["nrf52840dk/nrf52840", "qemu_cortex_m3"])
    ]


def test_a_mapping_as_a_key_is_a_yaml_error_not_a_crash():
    from jigworks.util.yamlio import YamlError, load_yaml

    with pytest.raises(YamlError) as e:
        load_yaml("tests:\n  - variants:\n      hw: {{ provider: lab }}\n")
    assert e.value.line == 3 and "doubled braces" in str(e.value)
