# Plan format (`jigworks.yaml`, v1)

The plan is the public contract between a project and Jigworks. It lives at the repo root, names
what to build, which tests to run and what hardware they need, and never names a lab, station or
serial number. JSON Schema: [`schemas/plan.schema.json`](https://github.com/jigworks-dev/jigworks/blob/main/schemas/plan.schema.json).
`jigworks check` validates everything below and prints the job graph per event.

## YAML rules

YAML 1.2, safe loader. Anchors and aliases are rejected. Unquoted `yes`, `no`, `on`, `off`,
`y`, `n` are rejected (quote them). Quote version-like strings: `schema_version: "1"`,
`toolchain: "zephyr-sdk@1.0.1"`, `rev: "B"`.

## Top level

| Key | Meaning |
| --- | --- |
| `schema_version` | `"1"` (required, quoted) |
| `name` | Project name (letters, digits, `.`, `_`, `-`) |
| `include` | Local YAML fragments merged into the plan (`builds`, `topologies`, `tests`, `gates`, `events`, `defaults`). Git refs: not yet |
| `defaults` | `toolchain`, `zephyr`, `esp-idf`, `manifest`, `timeout` (default `10m`), `env`, `runtime` |
| `builds`, `topologies`, `tests`, `gates`, `events` | Below |

`runtime` is where builds and simulated tests run ([decision 0008](decisions/0008-runtimes.md)):
`host` (the default), or a container image pinned by digest, `{ image:
ghcr.io/embeddedcontainers/zephyr:posix-1.0.1SDK@sha256:..., engine: docker }` (`engine`:
`docker` or `podman`, default the first on `PATH`). A build or a variant can set its own. A
`native_sim` or `bsim` test runs in its builds' runtime (`runtime_mismatch` otherwise), and a
container is a Linux runtime, so it satisfies their Linux-only rule. Builds run in it (the
project, build directory and west workspace mounted at their host paths), and so do
test-kit `native_sim` tests: one container per attempt, its nodes run in it, removed at
teardown; with an `ip` medium the container is the network (Jigworks adds `iproute2`,
`ping` and `nc` to the image). `bsim` tests run there too: Jigworks builds BabbleSim in the
image from the workspace's `tools/bsim/components` (once per image and sources, into the
environment when Jigworks built it, else `<home>/work/bsim`) and gives it to `*_bsim` builds
and the simulation. BabbleSim builds only on x86-64, so on Apple
silicon give `bsim` tests an amd64 image: Docker Desktop runs it under emulation
(`examples/ble-link` takes about 7 minutes there, BabbleSim's build included). Not yet (M4b): twister and command tests in one;
a run refuses them. On arm64 (Apple silicon), build `native_sim/native/64`: the default `native_sim` is a
32-bit x86 build. A Zephyr build adds the workspace's Python packages
(`scripts/requirements-base.txt`) to the image: Jigworks derives `jigworks-runtime:<hash>`
from it once per (image, requirements) and records both.

In a container the Zephyr sources come from the build's environment and the SDK from the
image ([decision 0010](decisions/0010-environments.md)), so the two must agree: the image's
SDK and the one Zephyr's `SDK_VERSION` asks for have the same major version (and match a
`zephyr-sdk@` pin). Jigworks reads the image's SDK from its config, without starting it: the
label `org.zephyrproject.sdk.version` (embeddedcontainers images), else `ZSDK_VERSION` in its
environment (Zephyr's own CI images), else the version in `ZEPHYR_SDK_INSTALL_DIR`
(`/opt/toolchains/zephyr-sdk-1.0.1`), from the local image or, before it's pulled, the
registry. An image of your own declares it with one line:

```dockerfile
LABEL org.zephyrproject.sdk.version="1.0.1"
```

With a declaration, a mismatch is refused before the environment is built, when the SDK the
Zephyr asks for is already known (in `<home>/envs/git`, or a repro's lock); in any case it's
refused before building the app. An image that declares nothing is looked into (where
`ZEPHYR_SDK_INSTALL_DIR`, CMake's package registry or `/opt/toolchains` point).

### Where jobs run

Each tool says what it needs from where it runs ([decision
0009](decisions/0009-tool-placement.md)): an OS, an architecture, access (`NET_ADMIN`,
`/dev/net/tun`, a probe, a serial port) or a program on `PATH`. `native_sim` needs Linux, and
x86 unless the target is `native_sim/native/64` (the default build is 32-bit); `bsim` needs
Linux and x86-64 (BabbleSim); the `ip` medium needs network namespaces (in a container, the
attempt gets them; on the host, Linux with `nsenter`, `ip` and `tc`); a Zephyr build on the host
needs `west`. A place is the host, or a container runtime: Linux, the image's architecture (if
the image is here; else unknown until it's pulled).

`jigworks check` prints, under each job, where it runs or why it can't, and warns:
`linux_only` (the place isn't Linux), `placement` (another requirement isn't met, e.g.
BabbleSim in an arm64 image) and `emulated` (an amd64 image on an arm64 engine: it runs, slower,
and its timing less steady). A run refuses a simulated test that can't run where it would, with
the same reasons, before building anything.

A lab test runs on its station's host, so it's placed on the stations it could get: what their
drivers need (a probe, serial access, `nrfutil`, `uhubctl`...) against that host. A station an
agent serves is checked against the profile the agent sent when it registered (OS,
architecture, device access such as membership of `dialout`, and which tools it has, with
versions); a station this machine serves, against this machine. `check` prints the stations a
job can run on and their host. It warns (`placement`), with what's missing, only when every
candidate station is an agent's and none of their hosts can: a station this machine is said
to serve is often checked elsewhere (in CI, on a laptop), where its tools mean nothing. An
agent that hasn't sent a profile yet (an older version) isn't held against the job.

`toolchain` is checked against what's installed: `zephyr-sdk@X.Y.Z` must match the SDK's
`sdk_version`, or the run fails. `esp-idf@v6.1` (a release) or `esp-idf@v6.1.1` (a patch) must
match the ESP-IDF in `$IDF_PATH` (default `~/esp/esp-idf`). `image@sha256:...` is recorded
(container builds: later).

### Environments

`zephyr` and `esp-idf` name the framework a build uses ([decision
0010](decisions/0010-environments.md)), at `defaults` or on a build (the build's wins):

| Value | Meaning |
| --- | --- |
| `zephyr: v4.5.0` | A ref of Zephyr's repository: a tag, a branch (resolved each run) or a commit. Short for `{ version: v4.5.0 }` |
| `zephyr: { version: v4.5.0, projects: [hal_nordic, cmsis_6] }` | The same, and these projects must be in the workspace |
| `zephyr: { manifest: west.yml }` | The project's own west manifest (`defaults.manifest: west.yml` is short for this) |
| `esp-idf: v6.1` | An ESP-IDF release (`v6.1`) or patch (`v6.1.1`) |

Each run resolves what its Zephyr and ESP-IDF builds use to a **lock**:
- Zephyr: every project of the west workspace at its commit, Zephyr's version, the SDK it
  asks for (its `SDK_VERSION`), and its Python requirements.
- ESP-IDF: its version and commit, `tools.json` and its Python requirements.

The lock's hash is the environment's **key**. The run's provenance records each environment
(key, lock, where it was found, what the plan named); each build record carries its key as
`environment.env`. `jigworks env show` resolves a project without running it, `env diff`
compares two environments (keys, or run ids), and `jigworks repro` reports how the rerun's
environment differs.

Which environment a build gets:

- A build whose plan names nothing uses the one Jigworks finds (the workspace `west` finds, or
  `$ZEPHYR_BASE`'s; `$IDF_PATH`), as before environments; it's recorded the same way.
- A build that names one gets the first match among that one, the environments **adopted**
  on this machine (`jigworks env adopt <path>`: a west workspace or an ESP-IDF checkout) and
  those Jigworks **built**. When none matches, Jigworks builds it (unless the machine's
  `environments.build` is `off`) in `<home>/envs/<kind>/<id>`, once, under a lock: for
  Zephyr, a west workspace of Zephyr's manifest at that commit (narrowed to `projects:`, plus
  BabbleSim when a target is `*_bsim`) or of the plan's manifest, cloned from the most
  recently used workspace here where it can, with its own Python environment (its
  requirements and its west, which its builds use) and BabbleSim built on x86-64 Linux; for
  ESP-IDF, the release's tag with `install.sh` for the chips built (tools shared in
  `<home>/toolchains/espressif`). The run shows `env  building ...` meanwhile.
  West runs in that workspace, with `ZEPHYR_BASE` set to its Zephyr and, if it has BabbleSim
  (`tools/bsim`), `BSIM_OUT_PATH` and `BSIM_COMPONENTS_PATH` set to its own; a test gets its
  builds' (a `bsim` test runs that BabbleSim). ESP-IDF builds get `IDF_PATH`.
- A host build of a named Zephyr gets the SDK that Zephyr asks for (its `SDK_VERSION`): that
  version, else the newest installed with the same major, looked for in `<home>/toolchains`
  first, then where the SDK installs itself (`~/zephyr-sdk-*`, `/opt`, CMake's registry); if
  none, Jigworks installs it into `<home>/toolchains` with the toolchains the targets need
  (and adds missing toolchains to SDKs it installed). A `toolchain: zephyr-sdk@X` pin must
  then be the one picked. A container build uses its image's.
- No match, with building off or failing, fails the run with what the plan wanted and what's
  there.
- `jigworks repro` rebuilds each build against the environment the original used, by key,
  rebuilding it from its recorded lock if it's gone.

Environments Jigworks built (and SDKs it installed) unused for `environments.keep_days` (90)
are deleted, at most once a day, except those a release run (event `tag`) still in the
results used. Below `environments.min_free_gb` (20 GB) free, the least recently used go first
(never one used in the last day), and if that isn't enough nothing is built. `jigworks env
prune [--dry-run] [--days N]` does it by hand; adopted and ambient environments are never
touched.

Several Zephyr versions can so share a machine: adopt a workspace per version. Jigworks never
changes an adopted workspace; its key is read again on each use, so a workspace updated by
hand is simply a different environment. Jigworks building environments itself comes later in
M4d. A tag's commit is asked of the remote once (west checks out commits, without tags) and kept
in `<home>/envs/tags.json`; a branch is asked each run.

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
| `system` | `zephyr` (default, `west build`), `esp-idf` (`idf.py build`) or `yocto` (`kas build`, [below](#yocto-builds)) |
| `source` | App directory, relative to the plan (default `.`) |
| `targets` | Zephyr: board targets, e.g. `nrf52840dk/nrf52840`, `qemu_cortex_m3`. ESP-IDF: chips, e.g. `esp32c3`, `esp32s3`. Yocto: machines, e.g. `qemuarm64` |
| `kas`, `machine`, `image` | Yocto only: the kas file (relative to the plan; several joined with `:`), the machine (the same as `targets: [<machine>]`) and the image, if not the kas file's `target` |
| `timeout` | This build's time limit (default `defaults.timeout`; for Yocto `6h` unless `defaults.timeout` is set) |
| `extra_args` | Zephyr: passed to CMake (`west build -- ...`). ESP-IDF: passed to `idf.py` before `build`, e.g. `-DSDKCONFIG_DEFAULTS=sdkconfig.ci` |
| `snippets` | Zephyr only: `west build -S ...` |
| `artifacts` | Globs relative to the build dir. Default: Zephyr `zephyr/zephyr.{elf,hex,bin}`; ESP-IDF `flasher_args.json`, `*.elf`, `*.bin`, and every image `flasher_args.json` names |
| `zephyr`, `esp-idf` | The framework this build uses, if not `defaults`' ([Environments](#environments)) |
| `command` | Replace the build system's command with a shell command. It gets `JIGWORKS_TARGET`, `JIGWORKS_BUILD_DIR`, `JIGWORKS_SOURCE`. It may write `qemu-command.json` (argv with `{kernel}`/`{workdir}`) for the QEMU provider |

Rebuilding the same source gives the same artifact, wherever it's checked out or built: a
Zephyr build maps the paths compilers write into the binary (debug info, `__FILE__`) to fixed
names, through `EXTRA_CFLAGS`, `EXTRA_CXXFLAGS` and `EXTRA_AFLAGS` (added after a plan's own)
and, for native_sim's runner, `NSI_BUILD_C_OPTIONS`:

| Path | Becomes |
| --- | --- |
| the west workspace | `/jigworks/ws` |
| the project (the plan's directory) | `/jigworks/plan` |
| the build's `source` | `/jigworks/src` |
| the build directory | `/jigworks/build` |

So `jigworks repro`, which rebuilds from a fresh checkout, compares artifacts byte for byte.
A debugger finds the sources through a substitution, e.g. in gdb
`set substitute-path /jigworks/src <your source>` (and `/jigworks/ws` for Zephyr's own).
`command:` builds and ESP-IDF builds aren't mapped (ESP-IDF has
`CONFIG_APP_REPRODUCIBLE_BUILD` for the same purpose).

### Yocto builds

A `system: yocto` build runs `kas build <kas file>` once per machine, in the kas image
(`ghcr.io/siemens/kas/kas:5.5`, by digest) unless the build names its own `runtime`
(`host` runs the `kas` on `PATH`). [Decision 0011](decisions/0011-yocto.md) has the design.

```yaml
builds:
  - id: image
    system: yocto
    kas: kas/qemuarm64.yml
    machine: qemuarm64
```

* Each build keeps a work dir per machine under `<home>/work/yocto/` (the layers kas checks out
  and bitbake's `TMPDIR`), so the next build reuses it. Downloads and sstate are shared by
  every build on the machine: `<home>/cache/yocto/{downloads,sstate}`.
* The machine's `config.yaml` limits builds (`builds: {cpus, memory}`,
  [Operating](operating.md#configyaml)): the container's CPUs and memory, and bitbake's
  `BB_NUMBER_THREADS` and `PARALLEL_MAKE`.
* Artifacts come from `tmp/deploy/images/<machine>/` under their stable (symlink) names. The
  default set: `*.rootfs.wic*`, `*.rootfs.ext4*`, the manifest, the SPDX SBOM,
  `*.qemuboot.conf`, `*.testdata.json`, the kernel (`Image`, `zImage`, `bzImage`), `*.dtb`
  and i.MX's boot image `imx-boot`.
* A kas file with NXP's layers (meta-freescale, meta-imx) builds only on a machine whose owner
  accepted NXP's EULA (`builds: {accept_licenses: [fsl-eula]}` in its `config.yaml`); `jigworks
  check` warns (`needs_license`). The plan can't accept it ([decision
  0012](decisions/0012-linux-stations.md)).
* The record keeps the kas lock (`kas dump --lock`) as the attachment `kas.lock.yml`, its hash
  as `environment.kas.lock` and each layer's commit as `environment.layer.<repo>`.
* A build killed mid-way (exit 130, 137 or 143: a Docker restart, say) leaves half-written
  objects. The runner cleans the recipes whose tasks were running (`bitbake -c clean`) and
  retries once; a build interrupted in an earlier run is cleaned before the next one starts.

## `tests[]`

| Key | Meaning |
| --- | --- |
| `id` | Test id |
| `build` | The build whose artifact the test uses (required for `runner: jigworks` without a `topology`) |
| `topology` | The topology (below) whose nodes the test runs on; its nodes carry the builds |
| `runner` | `jigworks` (test kit), `pytest` (pytest tests, below), `twister` (native_sim), `command` (JUnit XML in `$JIGWORKS_OUT`), `ptest` (a Yocto image's ptests, below), `oeqa` (Yocto's `testimage`, below) |
| `entry` | `path/to/file.py:name` for the test kit; a file, directory or node id (`file.py::test_x`) for pytest |
| `args` | Twister, pytest or `ptest-runner` arguments (`["-k", "not slow"]`), oeqa's suites (`TEST_SUITES`), or the command to run |
| `packages` | `ptest` only: the packages whose ptests run (default: every installed one) |
| `variants` | Map of name → variant (below); at least one |
| `needs` | Tests that must pass first (each of their selected variants) |
| `targets` | Narrow the targets this test runs on |
| `timeout`, `retries` | Per attempt; `retries` re-runs `failed` attempts (pass after fail = flaky) |
| `owner`, `severity` | Labels on the record (`blocker`, `critical`, `normal`, `minor`, `trivial`) |
| `limits` | Measurement name → `min`, `max`, `marginal_min`, `marginal_max`, `equals`, `regex`. Overrides the test's own limits; units in the values (`15uA`, `2s`) must match the declared unit |

### ptest tests

With `runner: ptest`, the test boots its Yocto build's image in QEMU and runs `ptest-runner`
on the console. The image needs `ptest-runner`, the packages' ptests and a root login without a
password (`empty-root-password`), as in `examples/yocto-qemu`:

```yaml
tests:
  - id: ptest
    build: image
    runner: ptest
    packages: [zlib, lzo, bzip2]
    timeout: 30m
    variants:
      qemu: { provider: qemu }
```

* QEMU is the build's own, run by its `runqemu` headless, with user-mode networking and in
  snapshot mode (nothing the test does persists), from the stored kernel and rootfs. So the
  test runs on the machine that built the image, which needs Python and `zstd`.
* The boot is checked in stages: the kernel (`Linux version`, 60 s), a login prompt (300 s),
  then a root shell (30 s). A stage that doesn't arrive is `kernel_timeout`, `login_timeout`
  or `shell_timeout`, and the test is `broken`. The phase `boot` measures `boot_time`.
* Each package becomes a group of cases `ptest:<package>`, one case per `PASS:`/`FAIL:`/`SKIP:`
  line, with the package's `DURATION:`. A package that times out or is cut off gets a failed
  case (`timeout`, `incomplete`). The output is the attachment `ptest.log`.

### oeqa tests

With `runner: oeqa`, the test runs Yocto's own runtime tests, `testimage`, which boots the image
in QEMU itself and tests it over SSH. `args` are the suites (`TEST_SUITES`); without them, the
kas file's or Yocto's defaults for the image.

```yaml
tests:
  - id: oeqa
    build: image
    runner: oeqa
    args: [ping, ssh, scp, date, df]
    variants:
      qemu: { provider: qemu }
```

* It runs `kas build --task testimage` again in the build's work dir, in the build's runtime and
  with the machine's build limits, so on the machine that built the image. A kas file of
  Jigworks's own adds `IMAGE_CLASSES += "testimage"`, boots QEMU headless with user-mode
  networking (`TEST_RUNQEMUPARAMS = "slirp nographic"`, no TAP or root) and sets the suites.
* testimage tests what's in the deploy dir, so the test checks that it holds the test's image
  before and after; if not (a later build replaced it, or testimage rebuilt it) the test is
  `broken` (`image_changed`).
* Each module becomes a group of cases `oeqa:<module>`, one case per `<Class>.<method>`, with
  its duration and, unless it passed, its log. QEMU that doesn't start is `boot_failed`
  (`broken`). The attachments are `oeqa.log` and this run's `testresults.json`.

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
| `provider` | `lab` (hardware), `qemu` (emulated), `native_sim` (a Zephyr `native_sim` build run as a process on the host; every runner), `bsim` (BabbleSim, below). `native_sim` and `bsim` need Linux (a Linux host or a container runtime; [where jobs run](#where-jobs-run)): elsewhere a run refuses a `jigworks`-runner test on them before building, and `jigworks check` warns |
| `target` | For `qemu`/`native_sim`, the target to run. For `lab`, narrows the expansion |
| `requires` | `lab` only: a selector (below), or a list with one selector per topology role (`- { role: client, board: nrf52840dk }`) |
| `impairments` | Replaces the topology medium's impairments for this variant (a clean `sim` and a lossy `sim-lossy`, picked by different events) |

A `lab` variant expands to one job per build target for which at least one inventory device has
a matching `target` and satisfies the selector. A `qemu` variant without `target` runs on the
build's `qemu_*` targets.

### Selectors

A map of label → constraint, matched against a device's labels merged over its station's:
exact value (`board: nrf52840dk`), set (`board: [a, b]`), revision comparison
(`rev: ">=B"`; letters compare alphabetically, numbers and dotted numbers numerically), presence
(`meter: true`) or absence (`meter: false`). Every device also has `target` and one label per
instrument kind wired to it.

## `topologies`

A test asks for a topology, not a station: the nodes it needs, by role, and the medium that
connects them. Tests address nodes by role (`t.node("client")`), so the same test can run with
a simulated variant and a hardware one.

```yaml
topologies:
  echo-pair:
    nodes:
      - { role: client, build: client }
      - { role: server, build: server }
    medium:
      kind: ip
      impairments:
        - { link: client-server, delay: 80ms, jitter: 20ms, loss: "2%" }

tests:
  - id: echo
    topology: echo-pair
    entry: tests/echo.py:test
    variants:
      sim: { provider: native_sim }
      sim-lossy: { provider: native_sim, impairments: [{ link: "*", loss: "10%" }] }
```

| Key | Meaning |
| --- | --- |
| `nodes` | One or more `{ role, build }`. Roles are unique; a test's jobs run on the targets every node's build shares. `provider` per node is reserved for mixed topologies (Phase 3) |
| `medium.kind` | `ip`, `ethernet`, `ble`, `ieee802154`, `uart`, `wifi` or `cellular`; at most one per topology |
| `medium.services` | Helper services started on the network (an echo server, a broker) |
| `medium.impairments` | `{ link, delay, jitter, loss, duplicate, reorder, rate }`; `link` is two roles joined by `-` (`client-server`), or `*` for every link |

A test without `topology` gets an implicit one-node topology, `dut`, with the test's `build`:
every existing plan keeps working. In a test, the only node is also `t.dut`, and each node's
image is `t.node(role).image` (`t.artifact` is the first node's). A one-node topology runs on a
station's device whatever the device's role in the inventory, and the record notes the topology
in its `environment`.

What runs today: one-node topologies on every provider; multi-node topologies on `native_sim`
(with or without an `ip`/`ethernet` medium), on `bsim` (`ble`) and on `lab`. `jigworks check`
rejects what doesn't run yet: `medium.services`, and a medium on a provider that can't simulate
it. On `lab`, a `ble` medium is the air between the boards: the same topology runs on BabbleSim
and on a station per role.

### Several stations at once

A multi-node topology on `lab` leases one station per role, all together or not at all, so a
job never holds one board while it waits for another. `requires` as a list gives each role its
selector (a role it leaves out takes any device of the target); a map applies to every role:

```yaml
variants:
  hw:
    provider: lab
    requires:
      - { role: central, board: nrf52840dk }
      - { role: peripheral, board: nrf52840dk, rev: ">=B" }
```

Each node is the matching device of its station, flashed with its role's image
(`t.node("central").image`) and logged as `console-<role>.log`; the record's `environment`
lists the stations by role. A role no device matches stops the run at `jigworks check`
(`lab_no_target`); roles that can't each have a station of their own are `unschedulable`. The
canary, teardown and health accounting run per station; a station diagnosis on such an attempt
counts against all of its stations, since the record doesn't say which board misbehaved.

### native_sim nodes

Each node of a `native_sim` test is its build's `zephyr.exe`, started when the test powers it
on (`t.node(role).power.on()`, after `flash(t.node(role).image)`), with its UART on the node's
console (`-uart_stdinout`) and logged as `console-<role>.log`. Node `i` (in role order) gets
the attempt's seed plus `i` (`-seed`, when the app has native_sim's entropy driver), so nodes
draw different random values (a random MAC, for one) and the same ones on a rerun; the
attempt's seed is the record's `seed`;
a variant's `seed` fixes it, and `jigworks repro` reruns with the original one. A test's nodes
take one `host` worker slot each (up to the pool's size). Teardown stops every node and checks
none is left: a node that outlives it is `sim_cleanup_failed` and the attempt `broken`. If the
test process itself is killed (a test that ignores its timeout, or a daemon that dies mid-run),
its teardown never runs: every simulator process it started is in a ledger, which the executor
sweeps when the attempt ends and the next engine sweeps after a crash. What it had to kill is
noted on the record (`orphans_killed`).

With an `ip` or `ethernet` medium, each attempt gets a network of its own (Linux; see
[operating.md](operating.md#simulated-networks)): a bridge and a TAP per node. Jigworks gives
each node its TAP, a MAC and an IPv4 address in `192.0.2.0/24` (`.1`, `.2`, ... in role
order) through native_sim's options (`-eth-if`, `-mac-addr`, `-ipv4-addr`), so the builds
need `CONFIG_ETH_NATIVE_TAP` and networking but no addresses of their own (a build with
`CONFIG_ETH_NATIVE_TAP_RANDOM_MAC` draws its MAC from its seed instead). The host side is
also `2001:db8::254/64`, the prefix Zephyr's network samples configure for IPv6. Impairments apply
in each direction (a `delay` of 80ms is 160ms round trip). A node's impairments follow the TAP it sends from, not
its MAC or address, so they apply whatever the firmware configures.

On `native_sim`, an app that uses Zephyr's POSIX API (`CONFIG_POSIX_API`, as Zephyr's socket
samples do) needs an embedded C library: picolibc, which comes with the toolchain or the west
module. Without one, Zephyr falls back to the host's C library, the app's `socket()` calls reach
the host instead of Zephyr's network stack (failing with errno 93, or blocking the whole
simulation in a host `accept()`), and the node never answers on the network. Apps that use
Zephyr's own APIs (`zsock_*`, the net shell) are unaffected.

In a test, `t.network` has
`address(role)`, `host_address` (`192.0.2.254`), `host_address6` and `run(argv)`, which runs a command on the
network (`ping`, `nc`, a test server):

```python
@phase
def reachable(t):
    res = t.network.run(["ping", "-c", "3", t.network.address("server")])
    assert res.returncode == 0, res.stdout
```

### BabbleSim nodes (`bsim`)

A `bsim` variant runs a topology's nodes as BabbleSim devices on one simulated 2.4 GHz radio,
for `*_bsim` builds (`nrf52_bsim`, `nrf5340bsim/...`); its medium, if it names one, is `ble`.
The host needs BabbleSim (see [operating.md](operating.md#babblesim)).

```yaml
topologies:
  hr:
    nodes:
      - { role: central, build: central }
      - { role: peripheral, build: peripheral }
    medium: { kind: ble }

tests:
  - id: hr-link
    topology: hr
    entry: tests/hr.py:test
    variants:
      sim: { provider: bsim, sim_length: 10s }
```

A node joins the simulation when the test powers it on after flashing its image, and it can
join once: it can't be power-cycled, reset or reflashed afterwards (`not_supported`); the
simulation waits until every node has joined. BabbleSim runs far faster than real time (ten
simulated seconds of a BLE connection take about 0.1 s), so the simulation is bounded by
`sim_length` (simulated time, default 60s): when it ends the devices exit and each console holds
the whole run, which `expect()` reads as usual. Console lines carry BabbleSim's prefix, the
device and the simulated time (`d_00: @00:00:01.000000  ...`); time a behaviour from those
stamps, not from `matched_at`, which is host time.

Seeds: the radio gets the attempt's seed and node `i` (in role order) the seed plus `i + 1`; a
variant's `seed` fixes it and `jigworks repro` reruns with the original. The same seed replays
the same run, console for console. The radio's activity (each device's Tx, Rx, RSSI and CCA, as
BabbleSim's CSV dumps) is attached under `radio/`. Teardown stops the devices and the radio and
removes BabbleSim's FIFOs; what outlives it is `sim_cleanup_failed`. A killed test process is
covered by the same ledger as native_sim's nodes.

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
