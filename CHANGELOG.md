# Changelog

Versions are git tags (`vX.Y.Z`); the package version comes from them.

## 0.12.1 (M6 step 5: the bench drills)

The FRDM-IMX93's power and link drills ([decision 0012](https://jigworks-dev.github.io/jigworks/decisions/0012-linux-stations/),
step 5): a power cut mid-write and mid-boot, a broken root filesystem, the USB link pulled.
Each now ends `broken` with a station diagnosis, and the station goes suspect or quarantined,
then requalifies; what they found is fixed below. Lease reuse (`share_lease`) is still to come.

* `jigworks lab check` runs a remote station's canary: the check's own lease ended only after
  the canary, so the agent found the station locked (`station lock ... is held`).
* SSH to a Linux board (the `recovery` driver's write and check, the SSH shell) sends keepalives
  (`ServerAliveInterval=5`, `ServerAliveCountMax=3`): a board that loses power mid-write is
  `image_write_failed` within ~15 s, not at the driver's timeout (found by the power-cut drill).
* `unexpected_reset` (station): U-Boot's banner again after the kernel started, while a board
  boots. A board that lost power mid-boot came back, and its second boot's login prompt was
  taken for the first's: the test went on and passed (found by the power-cut drill).
* A board's USB network link missing once its test image has booted is
  `network_setup_failed` (station), not `recovery_timeout`: the recovery Linux was fine.
* The `recovery` driver says when its SSH connection failed or was lost (ssh's exit 255), not
  the recovery Linux's last words (`Failed chdir '/home/root'`).

## 0.12.0 (Phase 2b, M6 steps 1–4)

### Linux stations: write, boot and test a Linux board ([decision 0012](https://jigworks-dev.github.io/jigworks/decisions/0012-linux-stations/), M6)

M6 so far: a Yocto image built for NXP's FRDM-IMX93, written to its eMMC, booted through U-Boot,
and its `ptest` and `oeqa` run on the board in the nightly. Still to come in M6: the bench
drills (power cut mid-write and mid-boot, a broken root filesystem, the network pulled) and
lease reuse (`share_lease`, still ignored).

* `config.yaml` `builds.accept_licenses: [fsl-eula]`: licenses this machine's owner accepts for
  its builds (NXP's EULA for i.MX firmware, `ACCEPT_FSL_EULA`); a plan can't accept one. A
  build stopped by one is `broken` with `license_not_accepted`, and `jigworks check` warns about
  kas files with NXP's layers (`needs_license`).
* Yocto builds collect i.MX's boot image (`imx-boot`) by default.
* The Linux boot sequence (M6 step 2, `station/linux.py`): U-Boot (stop at its prompt, run
  commands, boot), kernel, login and shell, each with its own timeout and diagnosis
  (`bootloader_timeout`, `kernel_timeout`, `kernel_panic`, `login_timeout`, `shell_timeout`,
  `ssh_unreachable`; all station kind). A shell over the console (commands with exit codes,
  files as base64) or SSH (scp). `ptest` boots through it, so it now also reports a kernel
  panic as `kernel_panic`.
* macOS bench hosts: after a power cycle the console reattaches only to the board's new USB
  device (macOS keeps the old one listed until the new one replaces it), and the wiring check
  passes when the device is replaced rather than waiting for its port to go away. Verified on
  an Intel Mac (macOS 13) with an ESP32-S3 on a VL817 hub.
* `examples/yocto-qemu` also builds its image for NXP's FRDM-IMX93 from NXP's BSP release
  `imx-6.18.54-2.2.0` (`kas/frdm-imx93.yml`).
* `fastboot` flash driver (M6 step 3, D38): writes a Linux board's eMMC over USB through
  U-Boot's fastboot with NXP's `uuu`, reaching U-Boot on the station's console. The disk image
  goes to the user area; `bootloader: true` also writes `imx-boot` to `boot0`, as `uuu -b
  emmc_all` does. Failures: `bootloader_timeout`, `image_write_failed`, or `device_gone` when
  the board's fastboot device never appears on the bench host.
* `examples/yocto-qemu` has its own layer (`layers/meta-jigworks`): `jigworks-usbnet` (a USB
  network link to the bench host on the board's USB device port, CDC NCM with fixed MAC
  addresses) in the FRDM image, and `jigworks-recovery`, a FIT image (kernel, device tree,
  busybox initramfs with SSH) that writes a board's eMMC where U-Boot has no USB (0012
  amendment 1). Yocto builds collect FIT images (`*.itb`).
* `recovery` flash driver (M6 step 3b, 0012 amendment 1): U-Boot starts the recovery Linux
  from the eMMC's last blocks; the image is streamed over SSH on the board's USB network link
  (found by its USB port, at a fixed link-local address), written, and its `.bmap` ranges read
  back and checked; it waits for the bench host's own link-local address on that interface
  before connecting. `recovery_timeout` (no recovery Linux, or no link) and
  `image_write_failed`; an image that would reach the recovery blocks is refused.
* `ptest` runs on lab stations too (M6 step 4): a Linux board is written by its flash driver,
  booted through U-Boot (stations whose flash driver is `recovery` or `fastboot`) and runs
  `ptest-runner` on its console. Such jobs run on the coordinator with the station leased,
  not on the build agent as QEMU's do. The example's `ptest-frdm` test runs on the FRDM-IMX93.
* A Linux board's canary (a station whose flash driver is `recovery` or `fastboot`) writes the
  known-good disk image (and checks the write against the `.bmap` beside it), boots it through
  U-Boot to a shell and looks for `expect` in the boot. With `health.reflash_after_job` that is
  the known-good image written back after each job (decision 0012, section 7).
* A remote Linux board is sent only the files its flash driver reads (the FRDM: ~29 of
  ~115 MB).
* `tests/bench/power_drill.py` cuts a Linux board at a point of its write or boot
  (`--after-console`, `--nth`, `--delay`), and a target with one station isn't expected to
  retry on a sibling.
* `oeqa` runs on lab stations too (M6 step 4): the build exports Yocto's runtime tests
  (`IMAGE_CLASSES += "testexport"`, `<image>:do_testexport`, `TEST_EXPORT_DIR` in the deploy
  dir; `testexport-*/testexport.tar.gz` is collected), the board is written and booted, and the
  station's agent runs `oe-test runtime` against it through a local port forwarded to its SSH
  on its USB network link (oeqa can't use an IPv6 link-local address; its ping test then skips,
  as under QEMU's user-mode network). The example's `oeqa-frdm` test runs on the FRDM-IMX93.
* The Linux boot sequence power-cycles a board with a bootloader stage (a board already running
  never shows U-Boot's banner after a plain power-on).
* kas builds stop git at the plan's directory (`GIT_CEILING_DIRECTORIES`), so a kas file's own
  layers are found the same way in a git checkout and on a build agent.
* `uhubctl` power `powers_console: false`, for boards whose console bridge has its own power:
  the console keeps reading through a power cycle, so the bootloader's first lines are seen.

## 0.11.0 (Phase 2b, M5)

### Yocto: builds, QEMU, ptest, oeqa and build agents ([decision 0011](https://jigworks-dev.github.io/jigworks/decisions/0011-yocto/), M5)

* `system: yocto` builds a kas file (`kas:`) for each machine (`machine:` or `targets:`) in the
  kas image, by digest, with a default timeout of `6h`. Each build keeps its work dir (layers
  and `TMPDIR`) under `<home>/work/yocto/` between runs; downloads and sstate are per-machine
  caches under `<home>/cache/yocto/`.
* `config.yaml` gains `builds: {cpus, memory}`: the build container's limits and bitbake's
  thread counts.
* Records keep the kas lock (`kas.lock.yml`), its hash and each layer's commit; artifacts are
  the deploy directory's images under their stable names.
* A build interrupted mid-way (exit 130, 137, 143) is cleaned of the recipes that were running
  and retried once; one interrupted in an earlier run is cleaned first.
* `jigworks check` reports a missing kas file (`missing_kas_file`). Builds gain `timeout:`.
* `runner: ptest` (M5 step 2) boots a Yocto image in QEMU through its build's `runqemu`
  (headless, user-mode networking, snapshot), verifies the boot in stages (`kernel_timeout`,
  `login_timeout`, `shell_timeout`: `broken`), runs `ptest-runner` with the test's `packages`
  and records each package's results as cases `ptest:<package>`.
* `runner: oeqa` (M5 step 3) runs Yocto's `testimage` in the build's work dir and runtime, with
  QEMU headless on user-mode networking and the test's `args` as `TEST_SUITES`, and records
  `testresults.json` as cases `oeqa:<module>`. The image in the deploy dir must still be the
  test's (`image_changed` otherwise); QEMU that doesn't start is `boot_failed`.
* Build agents (M5 step 4): `jigworks agent --builds yocto` runs whole build jobs. The
  coordinator sends every build of an offered system to such an agent (preferring one that
  holds the build's work dir), with the plan's directory as a tarball; the record, attachments
  and artifacts come back, and the image's `ptest`/`oeqa` tests run on the same agent. An agent
  can offer builds without stations. A Yocto work dir on an agent is keyed by the plan's repo,
  not its unpacked path.
* A daemon run of a repo loads the plan from the repo entry's `plan:` path (it loaded the
  checkout's root `jigworks.yaml`), so a plan can live in a subdirectory.
* Example: `examples/yocto-qemu` (core-image-minimal with ptests, `qemuarm64`, Yocto 6.0), with
  a ptest test of zlib, lzo and bzip2 and an oeqa test (ping, ssh, scp, date, df), run nightly.

## 0.10.0 (Phase 2b, M4c)

### Tool placement ([decision 0009](https://jigworks-dev.github.io/jigworks/decisions/0009-tool-placement/), M4c)

* Tools declare what they need from where they run, next to their use: `native_sim` (Linux;
  x86 unless `native_sim/native/64`), `bsim` (Linux, x86-64), the `ip` medium (network
  namespaces; `nsenter`, `ip`, `tc` on the host), a Zephyr build (`west` on the host), and the
  drivers (a probe, a serial port, `nrfutil`, `esptool`, `pyocd`, `uhubctl`...). One matcher
  checks a job against its place, the host (probed) or a container runtime (Linux, the image's
  architecture), and replaces the Linux-only rule. `jigworks check` prints where each job runs
  or why it can't, and warns `linux_only`, `placement` (BabbleSim in an arm64 image, now found
  before building instead of from its build log) or `emulated` (an amd64 image on an arm64
  engine); a run refuses a simulated test that can't run where it would, with the same reasons.
* Emulation is provenance (step 2): build and test records say where they ran
  (`environment.place`: host or container, OS, architecture) and, under emulation, the
  machine's own architecture and the engine. The index keeps an `emulated` flag per attempt
  (an existing index gains the column when opened). A test's report page keeps emulated runs
  out of its pass rate, retries, durations, duration chart and flakiness note, and summarizes
  them on their own; `jigworks repro` says when one side ran emulated and the other didn't.
* Agents describe their hosts (step 3): each registration carries a profile (OS, architecture,
  device access, tools found where the drivers would look, with versions), probed again every
  10 minutes. `jigworks status` shows it under the agent; the coordinator keeps it in
  `<home>/agents/<agent>.profile.json`. `jigworks check` places lab jobs on the stations they
  could get, against their host's profile (or this machine, for its own stations), names them,
  and warns when no agent's host among them has what the drivers need (not for stations this
  machine serves: `check` often runs elsewhere, in CI or on a laptop). Drivers declare their requirements from
  configuration alone, without opening anything.

### Environments in containers and a shared git store ([decision 0010](https://jigworks-dev.github.io/jigworks/decisions/0010-environments/), M4d step 4)

* A container build takes its sources from the chosen environment and its toolchain from the
  image, and the two are now checked before anything builds: the image's Zephyr SDK against
  the one that Zephyr asks for (same major) and against a `zephyr-sdk@` pin. The build's record
  names the image's SDK. (Zephyr 4.2 with an SDK 1.0.1 image used to fail inside CMake.)
  The image's SDK is read from its config without starting it: the label
  `org.zephyrproject.sdk.version`, else `ZSDK_VERSION` (Zephyr's CI images), else
  `ZEPHYR_SDK_INSTALL_DIR`'s directory name; from the local image, or the registry before it's
  pulled; an image that declares none is looked into. With a declaration, a mismatch is
  refused before the environment is even built, when the SDK that Zephyr asks for is known
  (`SDK_VERSION` at its commit in the git store, or a repro's lock).
* BabbleSim built inside a runtime for an environment Jigworks built lives in that
  environment (`.jigworks/bsim/<key>`), so it's removed with it; for adopted and ambient
  workspaces it stays in `<home>/work/bsim`.
* Built Zephyr workspaces share git objects through `<home>/envs/git/<project>`, bare
  repositories that `west update --name-cache` clones from (hardlinked). Each workspace's
  repositories go into the store once it's built; pruning an environment drops its refs and
  the objects nothing else needs. A shallow workspace isn't cloned from any more (git copies
  from a shallow repository, and the copy is shallow too): the first environment on a machine
  whose only workspace is shallow downloads the full histories once (about 1.3 GB for Zephyr
  4.5 narrowed to a few boards); each one after shares them instead of copying about 1.1 GB.
* Fixed: an environment built from an unnarrowed Zephyr manifest couldn't be read back ("built
  …, but couldn't read it back"): `west manifest --freeze` fails on the `optional` group's
  projects, which are inactive and never cloned. The lock is then made of the active projects
  (`--active-only`); workspaces that froze before keep their locks and keys.

## 0.9.0 (Phase 2b, M4b and M4d)

### Runtimes ([decision 0008](https://jigworks-dev.github.io/jigworks/decisions/0008-runtimes/), M4b)

* `runtime:` under `defaults`, on a build or a variant: `host`, or a container image pinned by
  digest (`runtime_unpinned` otherwise) run by Docker or Podman. A `native_sim` or `bsim` test
  runs in its builds' runtime (`runtime_mismatch`), and a container counts as Linux for them.
  Checked and compiled into the job graph.
* Builds run in a container runtime: through `docker run`, with the project, the build
  directory and the west workspace mounted where they are, only the build's own variables
  (the plan's `env`, `JIGWORKS_*`, `ZEPHYR_BASE`; not the host's `PATH` or `HOME`), the tool by
  name, and the container removed afterwards (a timed-out one too). The record names the
  image; the host's toolchain check skips them. Tests in a container runtime: not yet.
  Verified on an Apple-silicon Mac: Zephyr's hello world for `native_sim/native/64` builds in
  an arm64 `posix` image, reproducibly, and runs there. A local image's id (`sha256:...`,
  built and never pushed) counts as pinned.
* Test-kit `native_sim` tests run in a container runtime: the attempt starts one container
  (its images and directories mounted where they are, labelled, in the attempt's ledger
  before it starts), each node runs in it through `exec`, a stopped node is killed inside it
  (the client's death doesn't reach it), and teardown removes the container; a killed
  attempt's ledger sweep removes it too. So `native_sim` runs on a Mac with Docker. Not yet:
  other runners (twister, commands) in a container.
* A Zephyr build in a container runtime gets the workspace's Python packages
  (`scripts/requirements-base.txt`), which published images can't carry: Jigworks derives an
  image from the plan's with them installed, once per (image, requirements) and reused
  (`jigworks-runtime:<hash>`); the record names both images. So a plan names the published
  image as is.
* An `ip` medium in a container runtime: the attempt's container is the simulated network
  (`NET_ADMIN`, `/dev/net/tun`); `ip`, `tc` and `t.network.run` commands run in it as root,
  and each TAP belongs to the uid its node runs as. The image gets `iproute2`,
  `iputils-ping` and `netcat-openbsd` derived in, the way a workspace's Python packages
  are. Derived images accept a moved suite's codename (an image tracking `stable` may carry
  lists from before it moved). Verified: `examples/ip-ping` (clean and lossy) passes in a
  container on a Mac (Docker Desktop, arm64) and on Linux (rootful Docker Engine, amd64).
* BabbleSim in a container runtime: Jigworks builds it in the image from the west workspace's
  own sources (`tools/bsim/components`, or `$BSIM_COMPONENTS_PATH`), once per (image,
  component revisions), into `<home>/work/bsim/<key>` (about 20 MB, under a minute), and
  shares it: `*_bsim` builds get `BSIM_OUT_PATH`/`BSIM_COMPONENTS_PATH` pointing at it, and
  a `bsim` test's PHY and devices run in the attempt's container (killed inside, the
  container removed at teardown, radio dumps attached as before). A workspace without the
  BabbleSim sources gets a message saying how to add them. Verified: `examples/ble-link`'s
  `bsim` variants pass in a container on Linux (rootful Docker Engine, amd64) with no
  BabbleSim on the host's environment, and on a Mac (Apple silicon) in the same amd64 image
  under Docker Desktop's emulation. BabbleSim builds only on x86-64 (`-m32` libraries, an
  i386 OpenSSL): in an arm64 image Jigworks says so and points at an amd64 one.
* Container runtimes on Linux: the west workspace is found by its `.west/config` (no west on
  the host needed); derived images get a home any uid can read, with the image's root CMake
  registrations (the Zephyr SDK's) copied in; `--user` only on a rootful engine.
* Containers left by a Jigworks process that died (a build's container is in no ledger; a
  ledger can be lost) are removed when a run that uses the same engine prepares: they carry
  their owner's pid and start time as labels.
* A removed container is told from a missing one by the name the engine prints: Docker 29's
  `rm -f` of a missing container exits 0 silently, so every container-runtime attempt was
  noted `orphans_killed` after a clean teardown.

### Environments ([decision 0010](https://jigworks-dev.github.io/jigworks/decisions/0010-environments/), M4d)

* Keys and locks (step 1): a plan can name its framework, `zephyr: v4.5.0`,
  `zephyr: { version: ..., projects: [...] }`, `zephyr: { manifest: west.yml }` (`defaults.manifest`, previously ignored, now means this)
  or `esp-idf: v6.1`, at `defaults` or per build. Each run resolves its builds' environments
  to a lock and key, records them in provenance (and the key on each build record), keeps them
  under `<home>/envs/locks`, and fails with what it wanted and what's there when the machine's
  workspace isn't what the plan names. New `jigworks env show | list | diff`; `jigworks repro`
  shows how the rerun's environment differs instead of dumping both west locks.
* Side by side (step 2): `jigworks env adopt <workspace>` registers a west
  workspace (or ESP-IDF checkout); a build that names an environment gets the first match among
  the ambient and adopted ones, and runs in it: west in that workspace, its `ZEPHYR_BASE`, its
  BabbleSim (for its tests too), `IDF_PATH`, and on the host the SDK its Zephyr asks for
  (`<home>/toolchains` first). So Zephyr 4.2 and 4.5 projects can share a machine.
  `env list` shows what's here; `env forget` unregisters.
* Built by Jigworks (step 3): when no environment here matches what a build
  names, Jigworks builds it under `<home>/envs` (a west workspace at that Zephyr commit or of
  the plan's manifest, cloned from a workspace already here where it can, with its own
  Python environment and BabbleSim; or an ESP-IDF release), and installs a missing Zephyr SDK
  into `<home>/toolchains` with the toolchains the targets need. `environments.build: off` in
  `config.yaml` turns it off. `jigworks repro` builds against the original environment by key,
  rebuilt from its lock if it's gone. Built environments and SDKs unused for 90 days
  (`environments.keep_days`) are deleted, except those release runs used, and the least
  recently used go first below 20 GB free (`environments.min_free_gb`); `jigworks env prune
  [--dry-run]`. Locks now record each project's path, so environment keys changed once.
  Builds map the chosen environment's workspace to `/jigworks/ws`, so a repro from a rebuilt
  environment gives the same artifact.

### Other changes

* The examples and `jigworks init`'s template use Zephyr SDK 1.0.1 (Zephyr 4.4 and later);
  verified on Zephyr 4.5.0: `ble-link` and `ip-ping` pass on the Linux host and in containers
  on a Mac, `mcx-ticker` and `zephyr-hil-demo` build. `ip-ping` resolves the server before its
  measured pings: on 4.5 the lossy variant sometimes lost every ping to a failed ARP exchange.
* Rebuilding the same source gives the same artifact wherever it's checked out or built, so
  `jigworks repro` (which rebuilds from a fresh checkout) compares artifacts byte for byte:
  a Zephyr build maps the workspace, project, source and build directory to fixed names
  (`/jigworks/ws`, `/plan`, `/src`, `/build`) with `-ffile-prefix-map`, through
  `EXTRA_CFLAGS`/`EXTRA_CXXFLAGS`/`EXTRA_AFLAGS` (after a plan's own) and native_sim's
  runner (`NSI_BUILD_C_OPTIONS`). Before, only a rebuild in the same directory matched. A
  debugger finds the sources with `set substitute-path`.
* `jigworks repro` of a job that never ran (skipped, its build failed) refuses: there's
  nothing to compare. It said "reproduced".
* `native_sim` nodes get `-uart_stdinout` only when the executable has it: an app without the
  native UART driver (Zephyr's hello world, its console on stdout) refused the option and
  exited.

## 0.8.0 (Phase 2b, M2–M4)

### Report

* Test pages show the history across runs: the pass rate, first-try passes, retries and lab
  results, each station's share and median duration, a duration chart, and a table with one row
  per run (the station of every attempt, diagnoses, measurement values, result).
* A **Timeline** page: which station ran what, when, one bar per attempt, in sessions split at
  30-minute gaps, with how busy each station and the builds were.

### Topologies

* `topologies:` (Phase 2b M3): the nodes a test needs, by role, each with its build, and the
  medium between them with its impairments; a variant can override the impairments. Tests
  name one with `topology:` and address nodes by role (`t.node("sensor")`, whose image is
  `t.node("sensor").image`). A test without one gets the implicit one-node `dut` topology, so
  existing plans are unchanged. One-node topologies run on every provider now; `jigworks check`
  validates multi-node topologies and media (roles, builds, shared targets, impairment links,
  per-role `requires`) and says which providers don't run them yet.
* Multi-node topologies on the lab: one station per role, each matching its role's `requires`
  entry, leased together or not at all (a partial grab goes back untouched); stations may be on
  different agents. Canary, teardown and health run per station.

### Simulation

* `native_sim` runs test-kit and pytest tests: each topology node is its build's `zephyr.exe`
  on a console, so a two-node test runs as two processes addressed by role. The attempt's seed
  goes to every node and is recorded; `jigworks repro` reruns a simulated job with it. Nodes
  take one worker slot each; teardown checks none survives (`sim_cleanup_failed`). Zephyr
  builds keep `zephyr/zephyr.exe`.
* The `ip`/`ethernet` medium on native_sim: each attempt's nodes share a bridged network of
  their own (a TAP, MAC and address per node, `192.0.2.0/24`), with the topology's or the
  variant's impairments as `tc netem` per link. `t.network` gives node addresses and runs
  commands on the network. It runs in a user and network namespace: on Ubuntu, install the
  helper once with `sudo jigworks netns install` (an AppArmor profile for that one file, D30);
  `jigworks netns check` tries it. Impairments follow the TAP a frame was sent from, so they
  hold whatever MAC or address the firmware uses; each node gets its own seed.
* The `bsim` provider: a topology's nodes as BabbleSim devices on one simulated 2.4 GHz radio
  (`*_bsim` builds, `ble` medium), bounded by the variant's `sim_length` (simulated time,
  default 60s). The radio gets the attempt's seed and each node its own, so `jigworks repro`
  replays a run console for console; BabbleSim's radio dumps are attached under `radio/`.
* `native_sim` and `bsim` are Linux-only, and say so: a run on another host (macOS) refuses a
  test Jigworks would start them for, naming it, before building anything; `jigworks check`
  warns (the plan may still run on a Linux coordinator). A `command` or `twister` test on a
  `native_sim` variant only runs its command and is unaffected.
* A `ble` medium runs on the lab too (the air between the boards), so one topology runs on
  BabbleSim and on a station per role; `examples/ble-link` does both (heart-rate
  notifications and GATT write throughput).
* Nothing a simulated attempt starts outlives it, however it ends: simulators, BabbleSim's PHY,
  QEMU and the network helper are written to a ledger as they start, which the executor sweeps
  when the attempt ends (a killed test process never runs its own teardown) and the next engine
  sweeps after a crash; what had to be killed is noted on the record (`orphans_killed`).
* `jigworks repro` compares a simulated job's record too (artifact, seed, outcome,
  measurements, consoles); `--exact` requires them to match.
* Rebuilding the same source gives the same artifact: a build runs in a stable directory for
  its plan, build and target (compilers write that path into the binary), so a seeded
  simulation replays exactly across runs. A concurrent build of the same thing uses its own.
* `examples/ip-ping`: two native_sim nodes on a simulated network, clean and impaired.

### Fixes

* A flash that fails on a protected nRF chip (AP-Protect, as new nRF5340s ship) says how to
  unlock it (`nrfutil device recover`) instead of only an exit code; other flash failures name
  the tool and its last line of output.
* Stopping a simulated node that had just exited no longer breaks the attempt on macOS
  (`killpg` answers EPERM there); an attempt's runner error now leaves its traceback in
  `runner.log`.
* Scheduled events (`cron`) are documented as running in the daemon (they have since 0.2.0),
  and `jigworks check` no longer warns that `pr` events aren't triggered: the poller
  runs them when the repo has `pull_requests: true`.

### Docs

* The bench guide's service unit pins the Zephyr SDK (`ZEPHYR_SDK_INSTALL_DIR`) and ESP-IDF
  (`IDF_PATH`); the operator guide describes the report's pages.

## 0.7.0 (Phase 2b, M1)

### ESP-IDF

* `system: esp-idf` builds ESP-IDF projects with `idf.py`, for chips (`targets: [esp32c3]`).
  Jigworks finds ESP-IDF through `$IDF_PATH` or `~/esp/esp-idf` and sets up its environment
  itself, so `export.sh` isn't needed. `toolchain: "esp-idf@v6.1"` pins the release. Records
  carry ROM and RAM from `esp_idf_size`, and keep the images, `flasher_args.json`, `sdkconfig`
  and `dependencies.lock`.
* The esptool flash driver writes every image `flasher_args.json` names (bootloader, partition
  table, app) at its offset with the build's flash settings.
* Devices get a `chip` label from their esptool driver's `chip` setting, and an ESP-IDF job runs
  on a device whose chip matches its target.
* `jigworks.testkit.unity` runs an ESP-IDF Unity test app from a test: `unity.run(t, "[tag]")`
  picks tests from the app's menu, records each Unity test as a case, and fails the phase when
  one fails or the app crashes (the crash line names the test that was running).
* Tests can add their own results to the record with `t.add_cases(group, cases)`.
* `jigworks init` recognizes an ESP-IDF project and scaffolds for it: the chip from `--chip` or
  `sdkconfig.defaults`, the installed ESP-IDF release as the toolchain, a smoke test, and a
  build and test for a Unity test app in `test/`.
* A Unity selection that runs no tests fails (`allow_empty=True` allows it): it usually means a
  misspelt tag, or `TEST_CASE`s the linker dropped.
* Docs: [ESP-IDF projects](https://jigworks-dev.github.io/jigworks/esp-idf/).
* `examples/esp-idf-demo`: an ESP-IDF app with a smoke test (a CRC computed on the board checked
  against the host's) and a Unity test app for its component, on an ESP32-C3.
* Internally, Zephyr builds moved behind a build-system interface (`build/systems.py`) with no
  change in behavior.

### Gates

* A measurement gate can name a test (`test: power`) and gate on that test's measurement
  (`measurement: idle_current.idle_current`), per job against the baseline run's job for the
  same variant and target: `rule: "delta_pct <= 10"` catches idle current creeping up while
  it's still inside the test's limit. Values are shown in the measurement's unit, and the gate
  notes when the baseline ran on another station.

### Init

* `init` reports hub ports switched off through sysfs (how Jigworks leaves a port off) even
  without `uhubctl`, says what to check when it finds no board (`nrfutil device list`,
  `/dev/serial/by-id/`) and to rerun with `--force`, and "exists, kept" mentions `--force`.

### Fixes

* A plan or inventory with a mapping or list as a key (doubled braces, `{{ }}`) is a YAML
  error with its line, not a crash.
* A failed build's message names the first compiler, linker or CMake error (with the CMake
  error's reason), not the build tool's summary after it, and without terminal colors.
* A run claimed by the daemon the moment it was queued could leave its client following an
  event log nobody wrote to: `jigworks run` through the daemon (and `wait_for_run` before its
  0.6.0 workaround) waited forever, and the run's record could be reset to `queued`. The log
  and the placeholder record now exist before the run is queued.
* The fake board's state file is replaced atomically: an unlocked read during a write saw an
  empty state (a rare CI failure in the remote-agent tests).

### Docs

* A documentation site, [jigworks-dev.github.io/jigworks](https://jigworks-dev.github.io/jigworks/),
  built with MkDocs (Material) from `docs/` and the README's and changelog's sections, published
  to GitHub Pages from main. Pages keep their `docs/` paths; pull requests build it in strict
  mode, so broken links fail. Preview with `uv run --group docs mkdocs serve`.
* Code messages, the README and the changelog link to the site instead of `docs/` files.

### Releases

* The release workflow publishes nothing unless the `ci` workflow passed on the tagged commit
  (it waits while CI is still running).

### Plan

* Phase 2a's exit gate no longer waits on outside teams
  ([decision 0005](https://jigworks-dev.github.io/jigworks/decisions/0005-phase2a-gate-without-outside-teams/)): a
  clean-environment install rehearsal and a 100-run soak across both bench agents take their
  place.
* Phase 2a closed: the gate review is
  [decision 0006](https://jigworks-dev.github.io/jigworks/decisions/0006-phase2a-review/).

## 0.6.0 (Phase 2a, M8)

### Runners

* `runner: pytest`: tests written in pytest run against the attempt's node, leased for the whole
  pytest session. Fixtures `jigworks` (the test kit's `t`), `dut` and `station`;
  `jigworks.measure(name, value, unit, min=, max=)` records measurements the plan's `limits`
  apply to. Each test is a phase of the record and a case under its file; asserts are
  `failed`, driver errors diagnosed as in the test kit, fixture and collection errors (and no
  tests collected) `broken`. `entry` is a file, a directory or a node id; `args` go to pytest;
  pytest's output is attached as `pytest.log`.
* zephyr-hil-demo: `smoke-pytest`, the smoke test in pytest (`tests/hil/test_smoke.py`), on QEMU
  and on hardware.

### MCP

* `jigworks mcp` (D22, the `mcp` extra): the daemon's API as MCP tools over stdio: `status`,
  `list_stations`, `list_runs`, `get_run`, `start_run` (optionally waiting), `wait_for_run`,
  `get_test_record`, `list_attachments`, `read_attachment` (the end of a log by default),
  `repro_job`, `lease_station` and `end_lease`. Through the Unix socket, or a daemon's TCP API
  with `--url` and `JIGWORKS_TOKEN`; its leases are kept alive while it runs and ended when it
  exits. See docs/mcp.md.
* `DaemonClient` talks to a daemon over TCP with a token, as well as over its Unix socket.

### Docs

* An operator guide (`docs/operating.md`): the home directory, `config.yaml`, running the daemon,
  tokens and scopes, a TLS reverse proxy (Caddy, nginx), agents, backups and upgrades.
* An HTTP API reference (`docs/api.md`), generated from the OpenAPI document, which now names
  each call's token scope (`x-jigworks-scope`) and describes every call.

### Fixes

* The fake gpio driver answers writes in order: a release could be echoed before its press on a
  loaded machine.

## 0.5.0 (Phase 2a, M7)

### Test kit

* `subtest("wifi", [...])` groups main phases that report on their own: a failure stops the rest
  of the subtest, not the test. Subtests nest; each is a group in the record's case tree, and
  phase records carry their `subtest` path.
* `checkpoint()` stops the test (or the subtest it's in) if anything earlier in it failed.
* `@monitors(measurement, fn, period="100ms")` samples `fn(t)` on its own thread while a phase
  runs. Limits (the test's or the plan's) apply to every sample: one out of range fails the
  phase, naming when. The measurement records `samples` and a `summary` (min, max, mean, p99);
  the series is attached as CSV. A sampling error stops the monitor and is diagnosed (driver
  errors are the station's, others the test's).
* Out-of-limits messages show the value in the measurement's unit (`idle_current=774.5uA`), not
  in SI base units (`0.0007744819990184624`).

### Drivers

* gpio (D21): `t.dut.gpio.set(line, value)`, `get(line)` and `wait_edge(line, edge, timeout)` on
  lines named in the inventory. The `gpiod` driver uses libgpiod v2 on the bench host; `fake`
  simulates lines (and a board that echoes one to another) in the fake lab. `set` and
  `wait_edge` return bench-host times (the edge's kernel timestamp), and through an agent they
  run on the agent, so their difference measures the board, not the network. No edge is
  `edge_timeout` (kind `code`); a gpio the station doesn't have is `no_gpio` (kind `test`).
* meter (D21): a station instrument of kind `meter` (`ppk2` through ppk2-api, or `fake`).
  `t.meter.sample(rate, duration)` returns a series of currents (`mean`, `p99`, `max`, `min`,
  `charge`) and attaches it to the test as CSV; `t.meter.read()` is a short mean, for monitors.
  Through an agent the sampling runs there and the samples come back as float32. A missing meter
  is `no_meter` (kind `test`), a meter error `meter_failed` (`station`).
* `ina219` meter: a TI INA219 on the bench host's I2C bus (`smbus2`), with the shunt's value in
  the inventory. The bench guide explains swapping the module's 0.1 Ω shunt for 10 Ω (1 µA
  steps) and wiring it to an nRF52840 DK's current-measurement header (cut SB40, P22). An
  `offset` setting subtracts the chip's zero error, about 3 µA at 10 Ω on the bench module.
* The agent runs gpio and meter calls alongside board operations (power, flash, reset), as a
  local station does, so a monitor can read the meter while a phase uses the console; lease
  teardown waits for all of them.
* `west` flash: without west installed (an agent's host, typically), runners that can program a
  `.hex` themselves (`nrfutil`, `jlink`, `nrfjprog`, `pyocd`, `openocd`) do, and `lab check` no
  longer fails the station for it.
* Consoles record `sent_at`, when the last `send` went out, on `matched_at`'s clock:
  `matched_at - sent_at` is the board's response time, also behind an agent. The agent
  acknowledges each write with its own timestamp; until now a round trip timed with `t.clock()`
  through an agent included the console's 0.25 s playout delay (the demo's ping read ~290 ms).
* gpio lines take `drive: open_drain` (or `open_source`), and `set` returns the time just
  before it drives the line, so a board that answers within the write is still seen. A device
  with gpio matches `requires: { gpio: true }`.

### Report

* Traces: a series attachment (a meter's `meter-1.csv`, a monitor's CSV) is drawn on its run's
  page and on the test's page: each pixel column's min..max as a band and its mean as a line,
  the measurement's limits as reference lines, and a caption with the rate and summary. A run
  page shows its first 12.

### Examples

* zephyr-hil-demo: an `idle <s>` shell command (the console UART suspended while the board
  idles; `CONFIG_DEMO_IDLE_SUSPEND_CONSOLE`) and `tests/hil/power.py`, which measures idle
  current with the station's meter. The plan entry, its limit and the `power` gate are commented
  in `jigworks.yaml` until a bench station has a meter; the suite runs them on the fake lab,
  where a board whose sleep is broken fails the gate with the current trace attached.
* zephyr-hil-demo: the power test's limit is 30 µA (marginal above 22 µA), above what an
  nRF52840 DK reads asleep in its DEFAULT power mode (13-19 µA over six runs, with an INA219).
* zephyr-hil-demo: the `timing` test measures the ping round trip with `sent_at`/`matched_at`;
  on the bench, through the Pi's agent: 2.3 ms median, and the P0.03-P0.04 loopback `ok`.
* zephyr-hil-demo: a `response` test (`tests/hil/response.py`) presses button 1 from the bench
  host and times LED 1 (`button_echo on` in the firmware), commented in the plan until a station
  has the wiring (the bench guide's "Wiring a button and an LED"). On the bench, through the
  Pi's agent: 63 µs median, 100 µs max over 40 edges.

## 0.4.0 (Phase 2a, M5)

Remote stations: a bench host runs `jigworks agent`, the coordinator's daemon schedules onto its
boards over the network, and tests can't tell the difference. Verified on two bench hosts (a
Raspberry Pi 4 on Wi-Fi, an Orange Pi 5 over Tailscale) driven from a Mac.

### Remote stations (D18-D20)

* `jigworks agent` serves a bench host's stations to a coordinator daemon: HTTP per driver call,
  a WebSocket per console, artifacts cached by sha256. Tests can't tell a remote station from a
  local one. See [docs/remote-agent.md](https://jigworks-dev.github.io/jigworks/remote-agent/).
* Agents register with `POST /agents/register` using a token with the new `agent` scope.
  `jigworks status` shows each agent and its link. An edit to an agent's stations (labels,
  ports, power wiring) reaches the coordinator at the next registration.
* `lab`, `run` and `repro` on the coordinator see registered agents' stations; canaries,
  requalify and health checks run through the agent.
* A network cut mid-test is `broken` with `agent_unreachable` (a station diagnosis), never
  `failed`: also an outage shorter than the 15 s lost-agent limit that holds up a console
  `expect`. An agent silent for 15 s makes its stations `suspect` until it's back; the agent
  tears down a lease whose heartbeats stopped.
* Stations held by something else on the agent's host (its own daemon, `lab lease`) aren't
  scheduled; a lease that races one gets `station_busy`.

### Console timing

* `console.matched_at`: when the text an `expect()` matched arrived, on the `t.clock()` clock.
  Time output against output with it; `expect()` may return later than the line arrived.
* Across the network, console chunks carry the agent's timestamp and are replayed with their
  original spacing after a 250 ms jitter buffer: a 500 ms tick measures 497 ms from the Mac and
  on the bench host alike.
* The serial console stamps a line when its first byte arrives (it could be up to 100 ms late).
* A console counts as silent if only whitespace arrived (a line ending read on its own).
* Console drivers can be subscribed to (`Console.subscribe`), which is how the agent streams them.

### Bench drills and examples

* The drills run from the coordinator through the daemon and agents: `power_drill.py` cuts power
  on the agent's host over SSH, `unplug_guided.py` notices remote pulls, and the new
  `net_drill_guided.py` walks you through unplugging a bench host's network. The guided drills
  interrupt 3-minute tests (`hold` in the demo, `listen` in mcx-ticker), say "pull now" aloud on
  macOS and give you `--pull-window` seconds (150) to get to the bench.
* `examples/mcx-ticker`: NXP FRDM-MCXA153 flashed with pyOCD (`tick` measures the period;
  `listen` runs 3 minutes for the drills).

### Fixes

* The pyOCD flash driver's self-check (`lab check`) requires the probe to be visible and the
  target known, and points at the Linux udev rule (bench guide) or the missing device pack.
* CLI calls that run canaries (`lab requalify`, `undrain`, `lease` start and end) wait up to
  15 min for the daemon instead of 60 s; three canary cycles through an agent take over a minute.
* West builds set `ZEPHYR_TOOLCHAIN_VARIANT=zephyr` when it's unset (Zephyr 4.2 with CMake 4).

### macOS

* Serial ports by USB serial number: `port: usb:000683612121` (or `usb:<serial>#<n>` for a device
  with several ports) resolves through pyserial on macOS and Linux, every time the port opens.
  Works for the serial console, esptool, power-cycle reattach and `lab check --wiring`.
* CI runs the suite on macOS; [docs/macos.md](https://jigworks-dev.github.io/jigworks/macos/) lists what works and the gaps.

### Tests

* `JIGWORKS_TEST_REMOTE=1` runs the whole suite with the fake lab behind a loopback agent (a CI
  job), plus network faults (drop, delay, half-open) through a proxy and a local-vs-remote record
  equivalence test.

## 0.3.0 (Phase 2a, M4)

### Trust and approval (D17)

* `repos[].pull_requests: true` polls PR heads (`refs/pull/*/head`, GitLab
  `refs/merge-requests/*/head`) when the default branch's plan has an `events.pr`.
* PRs from a branch of the repo, or by an author with write access, are trusted. Fork PRs by
  anyone else are untrusted: their hardware jobs (or, with `trust.untrusted: wait`, the
  default, every job) wait as `pending_approval`. The run is `awaiting_approval`, pending on the
  forge, and the PR comment shows the approve command.
* `jigworks approve <sha>`, `POST /approvals` (lab scope) or a maintainer's
  `/jigworks approve <sha>` PR comment reruns that commit as `approved`. Approval is per commit.
* A commit on no branch or tag is never trusted, whoever submits it.
* Twister hardware variants run for trusted code only.
* Run records gain `trust`, `pr`, `author`, `approval`, `partial`; triggers `approval`, `repro`.
* Fix: a run of only some jobs (filters, repro) published commit statuses, the PR comment and
  chat messages as if it covered the commit (a repro of an old failure on main alerted
  "main failed"). Partial runs now publish nothing, can't be overridden, and repro runs are
  never a baseline.

### Guardrails and environments

* Flash guardrails refuse images that would lock a part (nRF APPROTECT/ERASEPROTECT, STM32
  option bytes, Kconfig that locks debug or burns ESP32 eFuses): `guardrail_refused`, kind
  `code`. Devices may set `allow_protection_writes`.
* Builds and tests never see the daemon's secrets (`env:` names in `config.yaml`,
  `JIGWORKS_INDEX_URL`); untrusted and approved runs get an allowlisted environment
  (`trust.env_allow` adds to it).
* Stations with a canary are reflashed with it after every job and lease
  (`health.reflash_after_job`, on by default).

### Operator commands

* `jigworks lab check` checks power wiring: each board's console port must go away when its
  hub port is switched off and come back when it's on (catches swapped cables after a move;
  `--no-wiring` skips it).
* `jigworks lab drain | undrain <station>`.
* `jigworks lab lease <station|labels> [--for 30m] [-c code]`: a Python shell with the
  station handle (`station`, `dut`, `flash(path)`).
* `jigworks repro <job-id> [--station S | --any-station]`: rebuild the job's commit, rerun it,
  compare outcome and provenance.
* API: `POST /stations/{id}/drain|undrain`, `/leases`, `/leases/{id}/heartbeat|end`,
  `/jobs/{id}/repro`, `/approvals` (all lab scope).

## 0.2.1

* The repository is public. README links are absolute (they work on PyPI); project URLs
  in the package metadata.

## 0.2.0 (Phase 2a, milestones 1–3)

The first release on PyPI: `pip install "jigworks[hardware]"`.

### Forges, chat, overrides (M3)

* Forge publishing (`repos[].forge`): commit statuses `jigworks/<project>` and
  `jigworks/<project>/<gate>` on GitHub, GitLab and Forgejo/Gitea (pending while running;
  `incomplete` stays pending), and one PR comment per project, edited in place on every run:
  gates, counts, failures by diagnosis, ROM/RAM deltas, links.
* Chat (`notify`): Slack, Matrix (hookshot) and Zulip incoming webhooks, and ntfy push
  notifications, for failures on main,
  the first pass after one, and station quarantines.
* `jigworks override <run> --reason R` (and `POST /runs/{id}/override`, `lab` scope): publish a
  run the lab blocked as success, with who and why. Refused unless every failed or broken job
  has only station diagnoses.
* `jigworks triage link|unlink|list`: known-issue links by diagnosis code or test, shown in the
  report and PR comments. The report groups failures by diagnosis code.
* `report.url` for links from statuses, comments and chat.
* A test failing only on a measurement limit gets a `limit_exceeded` diagnosis (kind `code`)
  naming the measurement, instead of none.
* Fix: `jigworks enqueue` (and the git hook) was refused by the API since M2.
* Gate records gain `kind` (`tests` or `measurement`); run records gain a filled `override`.
* Docs: [adopting Jigworks](https://jigworks-dev.github.io/jigworks/adopting/), a systemd unit in the bench guide.
* Releases publish to PyPI through trusted publishing (no stored token).

### HTTP API, tokens, webhooks, schedules (M2)

* The daemon's API moves to FastAPI (served by uvicorn): the CLI's Unix socket as before, plus
  an optional TCP listener (`api.listen`) where every request needs a token
  (`jigworks token create|list|revoke`; scopes `read`, `submit`, `lab`, `admin`).
* New endpoints: `/runs` (list), `/runs/{id}/jobs`, `/jobs/{id}`, `/jobs/{id}/record`,
  `/jobs/{id}/attachments[/{name}]`, `/stations`, `/stations/{id}/events`, `/leases`. OpenAPI
  document committed as `schemas/openapi.json`.
* Webhooks on `/hooks` for GitHub, GitLab and Forgejo/Gitea (`repos[].webhook_secret`): a
  verified push or tag polls the repo at once. Pull request webhooks are ignored until M4.
* Scheduled runs: plan events with `cron` start runs on the default branch.
* Run records gain `requested_by` (the token's name for runs started over TCP).

### PostgreSQL, device IDs, formats (M1)

* The index runs on PostgreSQL too (`jigworks[postgres]`, `$JIGWORKS_INDEX_URL`); CI runs the
  whole suite on both databases.
* nRF device ID read with `nrfutil device read` (FICR DEVICEID); `nrfjprog` no longer needed.
* Tool calls that time out kill their whole process group; a tool stuck in the kernel (a hung
  `uhubctl`) is abandoned after 2 s instead of blocking the station for minutes.
* Format compatibility fixtures: v1 plan, inventory and results from the reference bench must
  keep loading.
* Release plumbing: version from git tags, wheel checked in CI, tagged releases build a draft
  GitHub release.

## 0.1.0 (Phase 1: proof of concept)

Plans, job graphs and local builds with provenance; stations with `uhubctl`, `west`,
`esptool`, `pyocd` and `serial` drivers; the test kit, QEMU and Twister runners; the daemon,
queue, leases and git poller; canaries, station health, `broken` vs `failed` and retries on a
sibling; the index, gates and static report; `jigworks init` with board detection. Verified on
the reference bench ([decision 0003](https://jigworks-dev.github.io/jigworks/decisions/0003-phase1-review/)).
