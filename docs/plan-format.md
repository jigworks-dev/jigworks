# Plan format (`jigworks.yaml`, v1)

The plan is the public contract between a project and Jigworks. It lives at the repo root, names
what to build, which tests to run and what hardware they need, and never names a lab, station or
serial number. JSON Schema: [`schemas/plan.schema.json`](https://github.com/jigworks-dev/jigworks/blob/main/schemas/plan.schema.json).
`jigworks check` validates everything below and prints the job graph per event.

## YAML rules

YAML 1.2, safe loader. Anchors and aliases are rejected. Unquoted `yes`, `no`, `on`, `off`,
`y`, `n` are rejected (quote them). Quote version-like strings: `schema_version: "1"`,
`toolchain: "zephyr-sdk@0.17.4"`, `rev: "B"`.

## Top level

| Key | Meaning |
| --- | --- |
| `schema_version` | `"1"` (required, quoted) |
| `name` | Project name (letters, digits, `.`, `_`, `-`) |
| `include` | Local YAML fragments merged into the plan (`builds`, `tests`, `gates`, `events`, `defaults`). Git refs: not yet |
| `defaults` | `toolchain`, `manifest`, `timeout` (default `10m`), `env` |
| `builds`, `tests`, `gates`, `events` | Below |

`toolchain` is checked against what's installed: `zephyr-sdk@X.Y.Z` must match the SDK's
`sdk_version`, or the run fails. `esp-idf@v6.1` (a release) or `esp-idf@v6.1.1` (a patch) must
match the ESP-IDF in `$IDF_PATH` (default `~/esp/esp-idf`). `image@sha256:...` is recorded
(container builds: later).

## `builds[]`

One build job per target. Built-in measurements of phase `build`: `rom_bytes`, `ram_bytes`,
`build_time`.

An ESP-IDF build keeps `sdkconfig` in the build directory, not the project, so builds for
different chips don't interfere and the checkout stays clean. It also stores `sdkconfig` and the
component manager's `dependencies.lock` with the images. Its `rom_bytes` is the image's size in
flash and `ram_bytes` the chip's RAM in use, both from ESP-IDF's `esp_idf_size`. Its jobs run on
devices whose `chip` label matches the target: the label defaults to the esptool flash driver's
`chip` setting.

| Key | Meaning |
| --- | --- |
| `id` | Build id |
| `system` | `zephyr` (default, `west build`) or `esp-idf` (`idf.py build`) |
| `source` | App directory, relative to the plan (default `.`) |
| `targets` | Zephyr: board targets, e.g. `nrf52840dk/nrf52840`, `qemu_cortex_m3`. ESP-IDF: chips, e.g. `esp32c3`, `esp32s3` |
| `extra_args` | Zephyr: passed to CMake (`west build -- ...`). ESP-IDF: passed to `idf.py` before `build`, e.g. `-DSDKCONFIG_DEFAULTS=sdkconfig.ci` |
| `snippets` | Zephyr only: `west build -S ...` |
| `artifacts` | Globs relative to the build dir. Default: Zephyr `zephyr/zephyr.{elf,hex,bin}`; ESP-IDF `flasher_args.json`, `*.elf`, `*.bin`, and every image `flasher_args.json` names |
| `command` | Replace the build system's command with a shell command. It gets `JIGWORKS_TARGET`, `JIGWORKS_BUILD_DIR`, `JIGWORKS_SOURCE`. It may write `qemu-command.json` (argv with `{kernel}`/`{workdir}`) for the QEMU provider |

## `tests[]`

| Key | Meaning |
| --- | --- |
| `id` | Test id |
| `build` | The build whose artifact the test uses (required for `runner: jigworks`) |
| `runner` | `jigworks` (test kit), `pytest` (pytest tests, below), `twister` (native_sim), `command` (JUnit XML in `$JIGWORKS_OUT`) |
| `entry` | `path/to/file.py:name` for the test kit; a file, directory or node id (`file.py::test_x`) for pytest |
| `args` | Twister or pytest arguments (`["-k", "not slow"]`), or the command to run |
| `variants` | Map of name → variant (below); at least one |
| `needs` | Tests that must pass first (each of their selected variants) |
| `targets` | Narrow the targets this test runs on |
| `timeout`, `retries` | Per attempt; `retries` re-runs `failed` attempts (pass after fail = flaky) |
| `owner`, `severity` | Labels on the record (`blocker`, `critical`, `normal`, `minor`, `trivial`) |
| `limits` | Measurement name → `min`, `max`, `marginal_min`, `marginal_max`, `equals`, `regex`. Overrides the test's own limits; units in the values (`15uA`, `2s`) must match the declared unit |

### pytest tests

With `runner: pytest`, the attempt runs pytest on `entry`, in its own process, with the node
leased for the whole session. Tests take it through fixtures:

| Fixture | What |
| --- | --- |
| `jigworks` | The test kit's `t`: `artifact`, `measure(name, value, unit, min=, max=)`, `attach(name, data)`, `meter`, `clock()`, `node(role)` |
| `dut` | The device under test (`jigworks.dut`): `power`, `flash`, `console`, `gpio`, `meter` |
| `station` | The station handle, for topologies with several nodes |

```python
import pytest


@pytest.fixture(scope="module")
def booted(dut, jigworks):
    dut.power.cycle()
    dut.flash(jigworks.artifact)
    dut.console.expect("app ready", timeout="10s")
    yield dut
    dut.power.off()


def test_crc(booted, jigworks):
    booted.console.send("crc jigworks\r\n")
    m = booted.console.expect(r"crc (0x[0-9A-F]{4})", timeout="3s")
    assert m.group(1) == "0xFA57"
```

Each test becomes a phase of the record (`test_board.py::test_crc`), and a case under its
file. The test kit's rules apply: an `assert` or `pytest.fail` is `failed` (the code), a driver
error is diagnosed as the test kit does (a lost board is the station's: `broken`, retried), a
fixture or collection error is the test's (`broken`), and nothing collected is `no_tests`. The
plan's `limits` apply to `measure()` by name. pytest's output is attached as `pytest.log`; the
project's own `conftest.py` and pytest configuration load as usual.

### Variants

| Key | Meaning |
| --- | --- |
| `provider` | `lab` (hardware), `qemu` (emulated), `native_sim` (host; twister and command runners) |
| `target` | For `qemu`/`native_sim`, the target to run. For `lab`, narrows the expansion |
| `requires` | `lab` only: a selector (below) |

A `lab` variant expands to one job per build target for which at least one inventory device has
a matching `target` and satisfies the selector. A `qemu` variant without `target` runs on the
build's `qemu_*` targets.

### Selectors

A map of label → constraint, matched against a device's labels merged over its station's:
exact value (`board: nrf52840dk`), set (`board: [a, b]`), revision comparison
(`rev: ">=B"`; letters compare alphabetically, numbers and dotted numbers numerically), presence
(`meter: true`) or absence (`meter: false`). Every device also has `target` and one label per
instrument kind wired to it.

## `gates[]`

| Key | Meaning |
| --- | --- |
| `id` | Gate id |
| `tests` + `rule: passed` | Every job of these tests (or `test:variant`) the event selected must pass. `broken` makes the gate `unknown`, not `failed` |
| `measurement` + `rule` | `build.rom_bytes` / `build.ram_bytes` per target, e.g. `"delta_pct <= 1.0"`, `"value < 256KiB"`, `"delta <= 2KiB and delta_pct <= 1"` |
| `measurement` + `test` + `rule` | A test's measurement (`phase.name`), per job of that test (or `test:variant`), against the baseline run's job for the same variant and target: e.g. `measurement: idle_current.idle_current`, `test: power`, `rule: "delta_pct <= 10"` catches idle current creeping up while it is still inside the test's limit. The value counts even if the test failed; a job with no value makes the gate `unknown` (or `failed` if the job failed). If the baseline ran on another station the gate notes it |
| `targets` | Limit a measurement gate to these targets |
| `baseline` | A ref, commit or run id to compare with (default: last completed run on the same branch) |

Run outcome: `failed` if any gate failed, `incomplete` if any is `unknown`, otherwise `passed`.
Without gates, one implicit gate covers every job.

## `events`

`push` (with `branches` globs), `tag` (with `tags` globs), `manual`, and `pr` (with `branches`
globs for the PR's base: runs on PR heads when the repo's entry in `config.yaml` has
`pull_requests: true`; fork PRs wait for approval, see [Operating](operating.md)). Any other name is a scheduled event and needs `cron`
(`nightly: {cron: "0 2 * * *"}`): the daemon starts a run of it on the head of the repo's
default branch (or the event's first literal `branches` entry) when the time passes, in the
coordinator's local time; times missed while the daemon was down aren't caught up.
`jigworks run --event <name>` runs one by hand. `run` lists tests or `test:variant`;
omitted means every test and variant. An event that selects a test without the tests it `needs`
is an error. `targets` narrows the whole event. `fail_fast` is accepted and ignored for now.
