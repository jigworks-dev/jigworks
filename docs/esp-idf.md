# ESP-IDF projects

Jigworks builds, flashes and tests ESP-IDF projects the way it does Zephyr apps: the same plan,
stations, records, diagnoses and gates. This page covers what's different. A complete example,
with a smoke test and a Unity test app, is in
[examples/esp-idf-demo](https://github.com/jigworks-dev/jigworks/tree/main/examples/esp-idf-demo), and as a standalone repo to clone:
[jigworks-demo-esp-idf](https://github.com/jigworks-dev/jigworks-demo-esp-idf).

Supported: ESP-IDF v6.1 (tested with 6.1.1), on the machine that builds. Bench hosts don't need
ESP-IDF: they get the images and flash them with esptool (`pip install "jigworks[esptool]"`).

## Set up

1. Install ESP-IDF as its guide says, e.g. into `~/esp/esp-idf` with `./install.sh esp32c3`.
    Jigworks finds it through `$IDF_PATH`, or at `~/esp/esp-idf`, and sets up ESP-IDF's
    environment itself, so you don't need to source `export.sh` first.
2. In your project: `jigworks init --chip esp32c3`. It recognizes an ESP-IDF project (its
    `CMakeLists.txt` includes `project.cmake`), pins the installed ESP-IDF release, and writes a
    smoke test. If the project has a Unity test app in `test/`, it adds a build and a test for it.
    Without `--chip`, it uses `CONFIG_IDF_TARGET` from `sdkconfig.defaults`, else `esp32c3`.
3. `jigworks check`, `jigworks lab check`, `jigworks run`, as for Zephyr.

## The plan

```yaml
defaults:
  toolchain: "esp-idf@v6.1"     # a release; "esp-idf@v6.1.1" pins the patch

builds:
  - id: app
    system: esp-idf
    targets: [esp32c3, esp32s3]  # chips, not boards: one build job each
    extra_args: ["-DSDKCONFIG_DEFAULTS=sdkconfig.defaults;sdkconfig.ci"]

tests:
  - id: smoke
    build: app
    runner: jigworks
    entry: tests/hil/smoke.py:test
    variants:
      hw: { provider: lab }        # a station whose chip is the build's target
```

* `targets` are ESP-IDF targets (`idf.py --list-targets`). `jigworks check` warns about a
  target it doesn't know, such as a board name.
* `extra_args` go to `idf.py` before `build`. `snippets` are Zephyr-only.
* Each build runs `idf.py -B <build dir> -DIDF_TARGET=<chip> -DSDKCONFIG=<build dir>/sdkconfig
  build`. `sdkconfig` lives in the build directory, so your checkout stays clean and builds for
  different chips don't interfere.

## What a build records

* **Images:** everything `flasher_args.json` names (bootloader, partition table, app, OTA data),
  `flasher_args.json` itself, and the ELF, for decoding backtraces.
* **Provenance:** the ESP-IDF version, the resolved `sdkconfig`, and the component manager's
  `dependencies.lock` if the project has one.
* **Sizes**, from ESP-IDF's `esp_idf_size`, so size gates work unchanged:
    * `rom_bytes`: the image's size in flash;
    * `ram_bytes`: the chip's RAM in use (DRAM, IRAM and RTC memory, not flash-mapped
      regions).

A failed build's message is the first compiler, linker or CMake error in the log.

## Stations

An ESP-IDF job runs on a device whose `chip` label is the build's target. The label defaults to
the esptool flash driver's `chip` setting, so a station written for Zephyr already matches:

```yaml
  - id: esp32c3-a
    labels: { board: esp32c3_devkitc }
    devices:
      - role: dut
        target: esp32c3_devkitc/esp32c3     # used by Zephyr builds
        flash: { driver: esptool, port: /dev/serial/by-id/usb-Silicon_Labs_CP2102N-...-port0, chip: esp32c3 }
        console: { driver: serial, port: /dev/serial/by-id/usb-Silicon_Labs_CP2102N-...-port0, baud: 115200, dtr: false, rts: false }
```

With `chip: auto`, add the label yourself: `labels: { chip: esp32c3 }`.

`t.dut.flash(t.artifact)` writes every image at its offset, with the build's flash mode, size
and frequency. esptool resets the chip afterwards, so a test can expect the boot output next.

## Unity test apps

ESP-IDF's unit test apps (`unity_run_menu()`) wait on the console for a selection.
`jigworks.testkit.unity` makes it, records each Unity test as a case in the test record, and
fails the phase if any fails:

```python
from jigworks import phase, test
from jigworks.testkit import unity


@phase(kind="setup")
def flash(t):
    t.dut.flash(t.artifact)


@phase
def checksum(t):
    unity.run(t, "[checksum]", timeout="30s")  # "*" for all, '"name"' for one


test = test("unit", phases=[flash, checksum])
```

* `timeout` is per Unity test: the longest wait for the next result.
* A crash (Guru Meditation, abort, stack overflow) fails the test that was running, with the
  crash line as its message.
* A selection that runs no tests fails, unless you pass `allow_empty=True`. It usually means a
  misspelt tag, or test cases the linker dropped: the test app's component with the
  `TEST_CASE`s needs `WHOLE_ARCHIVE` in its `idf_component_register`.
* Tests that reset the chip (`[leaks]`, multi-stage tests) and `[multi_device]` tests aren't
  supported; select them out with a tag.

## Coming from pytest-embedded

Jigworks doesn't load pytest-embedded. Its `dut` fixture collides with Jigworks' own, and
Jigworks provides the flashing, console and lab handling it would otherwise do. To port a
`pytest_*.py` test:

| pytest-embedded | Jigworks |
| --- | --- |
| `dut.expect("...")` | `t.dut.console.expect("...")` in a test kit phase, or `dut.console.expect` with the [pytest runner](writing-tests.md) |
| `dut.write("...")` | `t.dut.console.send("...\r")` |
| `dut.run_all_single_board_cases()` | `unity.run(t, "*")` |
| `@pytest.mark.esp32c3`, `--target` | the build's `targets` and the variant's `requires` |
| `@idf_parametrize`, `sdkconfig.ci.*` | one build per configuration, with `extra_args: ["-DSDKCONFIG_DEFAULTS=..."]` |
