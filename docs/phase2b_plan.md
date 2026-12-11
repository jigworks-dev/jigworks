# Jigworks: Phase 2b plan (ESP-IDF, Linux and simulation)

**Status: sketch (Dec 2026).** Scope, decisions and milestone order, to agree before M1 starts.
Each milestone gets its detail when it starts, as in the [Phase 2a plan](phase2a_plan.md).

Companion to the [specification](jigworks_specification.md) and the
[Phase 2a review](decisions/0006-phase2a-review.md), whose borrow candidates and open items feed
this plan. [Decision 0007](decisions/0007-esp-idf.md) adds ESP-IDF to the project's scope, ahead
of Yocto. [Decision 0008](decisions/0008-runtimes.md) adds runtimes (where builds and simulators
run: the host, or a container) as milestone M4b, before Yocto. [Decision 0009](decisions/0009-tool-placement.md)
adds tool placement (what each tool needs from where it runs, and one matcher for it) as
milestone M4c, alongside Yocto. [Decision 0010](decisions/0010-environments.md) adds
environments (framework versions pinned by the project, kept side by side on each machine) as
milestone M4d.

**The claim to prove:** the model Phase 1 and 2a built for Zephyr (plans, stations, records,
gates) holds for a second MCU framework, for embedded Linux, and for tests spanning several
nodes, simulated and real, without a second vocabulary.

**Exit gate (spec, plus ESP-IDF):** one ESP-IDF project, one Yocto project and one multi-node
BLE or IP test suite run in CI, each in simulation or emulation where one exists and on real
boards. Like Phase 2a's (decision 0005), the gate is checked on the reference bench and in CI.

---

## 1. Success criteria

| # | Criterion | How it's checked |
| --- | --- | --- |
| 1 | An ESP-IDF project builds, is size-gated and passes a hardware test on ESP32-C3, through a bench agent | The ESP-IDF example in CI (build, sizes) and on the bench; a 20-run soak |
| 2 | A Yocto image (kas) passes ptest and oeqa on QEMU and on a real board written over USB (amended by [0012](decisions/0012-linux-stations.md)) | The Yocto example on the Linux host and the bench |
| 3 | A two-node BLE test passes on BabbleSim and on two nRF52840 DKs; a two-node IP test passes on native_sim with impairments | The multi-node examples in CI (simulated) and on the bench |
| 4 | A simulated run replays: same artifacts and seed give the same record (outcomes, measurements, console) | CI: run twice, compare |
| 5 | Simulation teardown always cleans up: no FIFO, shared memory, TAP device, namespace or process left after pass, fail, timeout or kill | CI: 100 runs mixing those endings, then a scan of the host |
| 6 | Linux lab failures are `broken` with a station diagnosis, never `failed`: image write, bootloader timeout, kernel panic, login timeout, SSH unreachable | Fakes for each; bench drills (pull the SD mux mid-write, power mid-boot) |
| 7 | Lease reuse: consecutive jobs on one Linux station skip reprovisioning when allowed, and the station still ends in teardown | Integration tests; provisioning count on the bench |
| 8 | Nothing regresses for Zephyr: the Phase 2a soak (criterion G) still passes, and v1 plan, inventory and record fixtures still load | The soak at the gate; the compatibility fixtures in CI |

---

## 2. Decisions to make (proposed defaults)

Numbered on from Phase 2a's D12–D23.

| # | Question | Proposed default | Needed by |
| --- | --- | --- | --- |
| D24 | The build-system seam | A small `BuildSystem` protocol: command, artifact layout, provenance, toolchain check, size measurements, flash layout. `zephyr` moves behind it unchanged; `esp-idf` and `yocto` implement it; `command:` stays the escape hatch. Designed in M1 with Yocto's needs written down (multi-file images, layer provenance, builds of hours), so ESP-IDF doesn't fix a two-MCU shape. | M1 |
| D25 | ESP-IDF targets vs stations | An ESP-IDF build's `targets` are chips (`esp32c3`, `IDF_TARGET`). Stations already carry the chip in the esptool flash settings; devices gain a `chip` label (filled in by `init`), and an ESP-IDF job matches a device by chip and the variant's `requires`. Zephyr matching is unchanged. | M1 |
| D26 | ESP-IDF version pin | `toolchain: "esp-idf@v5.x.y"`, checked against the ESP-IDF in `$IDF_PATH` before building (as `zephyr-sdk@` is today) and recorded in provenance with the project's `dependencies.lock` (component manager). | M1 |
| D27 | Flashing ESP-IDF images | From the `flasher_args.json` the build writes: several images at their offsets with the chip's flash settings. The esptool driver learns multi-image layouts; the bench host never needs ESP-IDF installed (the agent receives the images by hash). | M1 |
| D28 | ESP-IDF tests | The test kit and the pytest runner as they are, plus a small Unity helper (start the test menu, run cases, turn Unity output into checks), so ESP-IDF's Unity test apps run without pytest-embedded. pytest-embedded itself isn't loaded (its `dut` fixture collides with ours); a test written for it needs porting, and the docs say how. | M1 |
| D29 | A Linux host for builds and simulation | One x86_64 Linux machine (≥ 8 cores, 32 GB, ≥ 300 GB disk) becomes the reference coordinator, as a systemd service with a nightly schedule. Yocto, BabbleSim and native_sim need Linux; this also closes Phase 2a's "coordinator as a service" item. The Mac stays a development machine. | M2 |
| D30 | Simulated networks without root | Each topology runs in its own user and network namespace (`unshare`), where Jigworks can create TAP devices, a bridge and `tc netem` rules unprivileged; teardown is the namespace going away. Hosts without unprivileged user namespaces get a documented error. **Amended Dec 9, 2026:** Ubuntu (24.04 on, so the Linux host too) blocks unprivileged user namespaces through AppArmor (`kernel.apparmor_restrict_unprivileged_userns=1`). Jigworks ships a small `jigworks-netns` helper and an AppArmor profile allowing user namespaces for that helper only, installed once with `sudo`; the rest of the system keeps the restriction. Turning the restriction off system-wide and a `CAP_NET_ADMIN` helper without namespaces were rejected (the first weakens every program, the second loses cleanup by the namespace going away). | M3 |
| D31 | BabbleSim | Zephyr's `nrf52_bsim` and the BabbleSim components from the west manifest, built on the Linux host. Worker slots per provider (CPU, memory) as the spec describes; all nodes of a medium on one worker. | M4 |
| D32 | Yocto board | Amended by [0012](decisions/0012-linux-stations.md): the NXP FRDM-IMX93 as the Linux board, built from NXP's `meta-imx` release, its eMMC written over USB through U-Boot's fastboot (D38), or by a recovery Linux on the eMMC where U-Boot has no USB (0012 amendment 1, proposed). The SDWire and the `storage` driver leave Phase 2b. (Was: a Raspberry Pi 4 and an SDWire.) | M6 |
| D33 | Lease reuse | `share_lease: true` on a test lets the scheduler keep a Linux station leased across consecutive jobs of one run that need the same image; the known-good image and teardown run when the run's last such job ends or on any failure. Not offered for MCU stations (flashing takes seconds). | M6 |
| D34 | Runtimes | Where a job's processes run, independent of the provider: `host` (default) or `container` (an image pinned by digest, run by Docker or Podman). A build and the simulated tests of its artifact share a runtime; paths are the same inside and out; one container per simulated attempt; containers are labelled and swept like the ledger's processes. `native_sim` and `bsim` need a Linux runtime, which a container gives on a Mac. Refines D29: the reference platform stays Linux. [Decision 0008](decisions/0008-runtimes.md) | M4b |
| D35 | Tool placement | Tools (in providers, build systems, drivers) declare what they need: `os`, `arch`, `access` (USB, serial, probe, GPIO, `NET_ADMIN`/tun, display, dongle). Places (the coordinator, each agent host, each container runtime) describe themselves in probed profiles: OS, architecture, emulation, reachable and passable resources, tools. One matcher behind `jigworks check` and the scheduler replaces the special cases. Emulation meets `arch`, never `access`, and is recorded in provenance; emulated timing is kept apart. Hardware binds a tool to the station's host; a Windows-only tool goes through a shim (a Windows VM beside a Linux agent) before any Windows agent. [Decision 0009](decisions/0009-tool-placement.md) | M4c |
| D36 | Environments | A plan names its framework by manifest (`zephyr: { manifest: west.yml }`) or version (`zephyr: v4.5.0`, optionally narrowed to `projects:`; `esp-idf: v6.1.1`; kas for Yocto), at defaults, build or variant. A run resolves each to a lock (frozen manifest, derived SDK and toolchains, Python requirements) whose hash is the environment key, recorded with the lock. Instances are immutable, side by side under `<home>/envs/<kind>/<key>`, sharing SDKs, venvs per place, git mirrors and Yocto caches; existing workspaces are adopted; plans naming nothing use the ambient one. Jigworks builds missing instances by default (off per machine); unused ones go after 90 days unless a kept record needs them; a free-space floor. [Decision 0010](decisions/0010-environments.md) | M4d |
| D37 | Yocto | `system: yocto` builds a kas file in the kas image (a runtime); targets are machines. The kas lock is the environment's lock; layers are an instance, while downloads and sstate are per-machine caches (100 GB sstate, 50 GB downloads by default, trimmed least recently used) and `TMPDIR` is kept per build. Build limits come from the machine's config. Heavy builds go to build agents (homelab), which fetch the source, build with their own caches and send back records and artifacts. QEMU boots headless in snapshot mode with staged verification (kernel, login, shell; failures are `broken`); `ptest` and `oeqa` results are cases. An interrupted build is retried once after cleaning the recipes that were running. [Decision 0011](decisions/0011-yocto.md) | M5 |
| D38 | Writing a Linux board | The `fastboot` flash driver, or (0012 amendment 1, proposed) the `recovery` driver for boards whose U-Boot has no USB: stop U-Boot, `fastboot 0`, and `uuu` writes the root filesystem to the eMMC's user area; the bootloader only when a station asks. One boot sequence (bootloader, kernel, login, shell, SSH) with station-kind diagnoses; NXP's EULA accepted per build machine in `config.yaml`, never by a plan. | M6 |

---

## 3. Milestones

About 20 weeks for one engineer: the spec's 4–5 person-months for Linux and simulation, plus
ESP-IDF. Order: what needs no new hardware first, then what needs the Linux host, then what
needs the Linux board and SD mux.

### M1 · Build-system seam and ESP-IDF (3 weeks)

- D24's protocol, with Zephyr moved behind it and no change to its plans, records or behavior.
- `system: esp-idf`: `idf.py build` per chip; artifacts (bootloader, partition table, app,
  `flasher_args.json`, ELF, map); provenance (ESP-IDF version and commit, `sdkconfig`,
  `dependencies.lock`); ROM and RAM from `idf.py size`, so size gates work unchanged.
- Multi-image flashing in the esptool driver (D27); chip matching (D25).
- `jigworks init` for an ESP-IDF project; an example (`examples/esp-idf-demo`) with a smoke
  test and a Unity test app (D28).
- Bench: the example on the Pi's ESP32-C3s through the agent; a 20-run soak (criterion 1),
  which also covers Phase 2a's "ESP32 stations in a soak".

**Status (Dec 9, 2026): done, released as 0.7.0.** ESP-IDF v6.1.1; `examples/esp-idf-demo`
and the [jigworks-demo-esp-idf](https://github.com/jigworks-dev/jigworks-demo-esp-idf) repo;
[ESP-IDF guide](esp-idf.md). Soak (criterion 1): 20/20 runs passed on the bench's two
ESP32-C3s through the Pi agent, 40 hardware tests, all on their first attempt with no
diagnoses (smoke 12.5–15.5 s, Unity tests 14.0–20.9 s, about 1 run a minute). The first
hardware runs found two bugs the unit tests hadn't: a Unity selection that ran nothing passed
(the demo's test app dropped its `TEST_CASE`s at link time), and failed builds reported the
build tool's summary instead of the compiler's error. Both fixed.

**Release 0.7.0** after M1: ESP-IDF support is useful before the rest of the phase.

### M2 · The Linux host (1 week)

- D29: the coordinator on the Linux host as a systemd service, the bench agents re-pointed at
  it, a nightly schedule running the examples' hardware tests.
- Phase 2a carry-overs that need only this: a live fork PR from a second GitHub account
  (criterion 3 of Phase 2a), and the report's per-test history and station timeline (the Allure
  candidates from decision 0006) if they fit.

**Status (Dec 9, 2026): the coordinator has moved and the fork PR passed; the nightly's first
runs are open.** The Linux host is a Lenovo laptop (i7-1165G7, 8 threads, 32 GB, 240 GB NVMe, Ubuntu
26.04) on the bench network and the tailnet: below D29's 300 GB, enough for now, revisit for
Yocto in M5. It runs jigworks 0.7.0 from PyPI as a systemd user service (lingering on) with a
Zephyr 4.2 workspace, Zephyr SDK 0.17.2 and ESP-IDF v6.1.1, and polls `jigworks-demo-fw` and
`jigworks-demo-esp-idf` every 5 minutes. The Pi 4's agent registers with it instead of the Mac.
Both demo repos have a `nightly` event at 2:00 (every test). The first manual runs passed:
the Zephyr demo on an nRF52840 DK, and the ESP-IDF smoke and Unity tests on the two C3s.

Update (Dec 10, 2026): the coordinator and both agents (Pi, Beelink) run jigworks 0.9.0; the
coordinator's workspace is Zephyr 4.5.0 with SDK 1.0.1. `jigworks-demo-fw` was renamed
[`jigworks-demo-zephyr`](https://github.com/jigworks-dev/jigworks-demo-zephyr) (old links
redirect) and pins SDK 1.0.1: its nightly had stopped at the toolchain check once 0.17.2 was
gone.

Phase 2a's criterion 3, live
([jigworks-demo-fw#2](https://github.com/jigworks-dev/jigworks-demo-fw/pull/2)): a second
account with read access opened a PR from its fork. The coordinator marked it untrusted,
skipped both jobs (nothing built, no lease), set the commit status to pending with the approve
command and posted the PR comment. A maintainer's `/jigworks approve 46787c151d` was picked up
within a minute; the build and the hardware test ran and the statuses went green. The fork then
pushed a second commit and approved it itself: the new commit waited for approval again, and
the author's own approval was ignored (no write access). The Pi agent runs as a systemd user
service; the Pi's old rehearsal daemon is disabled.

### M3 · Topologies, native_sim and IP fixtures (3 weeks)

- `topologies:` in the plan (the spec's syntax), roles in tests, the implicit one-node `dut`
  topology so every existing plan keeps working.
- The test kit on `native_sim` (today Twister only), worker slots, the simulated lifecycle
  (allocate, media first, nodes, health, phases, teardown with verified cleanup).
- `ip` fixtures in a namespace (D30): TAP, bridge, `netem` impairments, helper services; a
  variant overriding `impairments`.
- Example: a two-node IP test (a client and a server on native_sim), clean and lossy variants.

**Status (Dec 9, 2026): in progress.** Topologies in the plan format are in: `topologies:`
with nodes, builds, a medium and impairments, the implicit `dut` topology, roles in tests
(`t.node(role)` with each node's own image), and `jigworks check` rules for all of it. One-node
topologies run on every provider. native_sim runs in the test kit: a node per role, each its
build's `zephyr.exe` on a console, with a recorded seed that `repro` reuses, a worker slot per
node and checked cleanup; checked on the Linux host with two nodes of Zephyr's shell sample.
The `ip` medium is in: a bridged TAP per node in a user and network namespace, impairments as
`tc netem` per link, `t.network`, and `jigworks netns install` (the AppArmor profile, D30
amended), which CI installs and exercises on GitHub's Ubuntu runner. On the Linux host (helper
installed Dec 9): two Zephyr native_sim nodes (the net shell) ping each other through it and
the host reaches both; with `delay: 50ms, loss: 20%` on their link, 5 of 20 pings come back
at 152 ms on average, against 20 of 20 at 38 ms clean. Found on the way: nodes need distinct
seeds (a random MAC from the same seed collides), impairments must follow the sending TAP
rather than an assumed MAC, and POSIX-API apps on native_sim need picolibc (with the host's C
library their sockets are the host's). Next:
multi-station leases (M4).

### M4 · BabbleSim and multi-node BLE (3 weeks)

- The `bsim` provider (D31): PHY first, nodes, seed and simulated length recorded, FIFO
  cleanup verified (criterion 5).
- Multi-node `requires` on the lab provider: one station per role, leased together or not at
  all.
- Example: BLE connect and throughput between a central and a peripheral, on bsim and on the two
  nRF52840 DKs (criterion 3); replay from the seed (criterion 4).
- Measurement series (the OpenHTF candidate from decision 0006), if throughput or RSSI over
  time needs it.

**Status (Dec 9, 2026): in progress.** Multi-node `requires` on the lab is in: one station per
role by bipartite matching over the free stations (healthiest first), held unleased until every
role has one, then leased together; per-station canary, teardown and health; consoles and the
record's stations by role. Tested on the fake lab, locally and through a loopback agent,
including contention with single-station jobs; on the bench, a two-node topology leased both
nRF52840 DKs through the Pi's agent and measured both blinking at 1.0015 s.

The `bsim` provider is in (D31): one PHY per attempt, a device per node, bounded by
`sim_length`, seeds for the PHY and each device, radio dumps attached, FIFOs checked at
teardown. On the Linux host (BabbleSim built in the west workspace), Zephyr's heart-rate
central and peripheral (`nrf52_bsim`) connect, subscribe and notify once a simulated second;
ten simulated seconds take ~0.1 s. Rerunning with the recorded seed reproduced both consoles
and the radio dump byte for byte; another seed diverged.

The same topology runs on the bench: a `ble` medium on `lab` is the air between the boards.
`examples/ble-link` (Zephyr's heart-rate samples) passes on both: `sim` at 1.000 s per
notification in ~0.1 s, `hw` on the two nRF52840 DKs at 0.99 s in ~40 s, flashing included. On
the boards, console lines reached the host in pairs (3 ms apart, every 2 s: the serial path);
the test measures the rate over eight intervals. Its `throughput` test (Zephyr's GATT write
samples, both directions at once) measured 312 kbit/s each way on BabbleSim and 289/282 kbit/s
on the DKs.

### M4b · Runtimes (2 weeks)

[Decision 0008](decisions/0008-runtimes.md), D34. A build or a simulated test runs on the host
or in a container from a pinned image, so a Mac runs the simulated examples in an
[embeddedcontainers](https://github.com/embeddedcontainers/zephyr) Zephyr image.

- The runtime model: `runtime:` under `defaults`, on a build or a variant; `jigworks check`
  refuses a tag (a digest is required) and a simulated variant whose runtime differs from its
  build's; the image digest in the record's provenance; the engine seam (`spawn`, `exec`,
  `stop`, labels) for Docker and Podman, and a fake engine CLI for tests.
- Builds in a container runtime, with paths identical inside and out.
- Simulated attempts in one container each: native_sim, its `ip` medium (`NET_ADMIN`,
  `/dev/net/tun`), then BabbleSim.
- Containers in the child ledger and the engine's startup sweep.

**Done when:** on the Mac with Docker Desktop (arm64), `examples/ble-link` and
`examples/ip-ping` pass in an embeddedcontainers image and replay exactly, and a killed attempt leaves no
container.

**Done (Dec 2026).** On the Mac: `examples/ip-ping` passes natively in an arm64 `posix` image,
and `repro` rebuilds its artifact byte for byte; its measurements don't replay, as the spec
says of anything on a host network (native_sim runs in real time). `examples/ble-link`'s
BabbleSim tests pass in the published amd64 image under emulation (BabbleSim builds only on
x86-64) and replay exactly. A run killed mid-attempt leaves its container, and the next run
removes it. The same examples pass on the Lenovo (rootful Docker Engine). The published arm64
`posix` image carries SDK 1.0.1, which Zephyr 4.2 refuses (it wants SDK 0.x), so the arm64
checks used the same Dockerfile built locally for SDK 0.17.2. Twister and command tests in a
container are left for M4c, where placement decides which runner can run where.

### M4c · Tool placement (2 weeks)

[Decision 0009](decisions/0009-tool-placement.md), D35. What a tool needs, what a place has,
and one matcher between them.

- Requirements declared for the existing providers, build systems and drivers; place profiles
  for the host and container runtimes; the matcher behind `jigworks check` and the scheduler.
  The Linux-only rule, the drivers' run-time `tool_missing` checks and the BabbleSim
  architecture message fall out of it, with the same or clearer messages.
- Emulation in provenance (requested arch, host arch, emulator); emulated runs kept apart in
  timing and flakiness reports.
- Agents send their profiles when they register; `jigworks status` shows them.

**Done when:** `jigworks check` explains, for every job of the examples, where it can run on
the Mac, the Lenovo and the bench agents, or why it can't anywhere; and an emulated run's
record says so. The Windows tool shim (the decision's step 4) waits for a real Windows-only
tool and isn't part of M4c.

Progress: step 1 (requirements and the matcher) is in: native_sim, bsim, the `ip` medium,
Zephyr builds and the drivers declare what they need; places are the host and container
runtimes; `jigworks check` prints each job's place or why it can't run there, and the engine's
refusal goes through the same matcher (the Linux-only rule is gone). Lab jobs run on their
station's host, which agents describe in step 3. Step 2 (emulation in provenance) is in:
records carry `environment.place`, the index an `emulated` flag, and test pages keep emulated
runs apart; verified on the Mac with `ip-ping` in the amd64 image (both records say x86_64
emulated on arm64 by docker). Step 3 (agent profiles) is in: agents send their host's profile
with each registration, `jigworks status` shows it, and `check` places lab jobs on stations by
their host. Verified Dec 10 on the Lenovo with the `pi` (linux/arm64) and `beelink`
(linux/x86_64) agents: both profiles show in `status`, and `jigworks-demo-zephyr`,
`esp-idf-demo` and `zephyr-hil-demo` check clean with each lab job naming its stations and agent.
On the Mac, `zephyr-hil-demo`'s own inventory warns that this machine lacks `nrfutil` and
`uhubctl`. M4d's step 4, folded in here, is in: a container build's image SDK is checked
against the chosen Zephyr (and the pin) before building, and recorded; BabbleSim built in a
runtime lives in the environment Jigworks built; built workspaces share git objects through
`<home>/envs/git`. Verified on the Mac: `ip-ping` with `zephyr: v4.5.0` in the arm64 image
records SDK 1.0.1 and passes; a `zephyr-sdk@1.0.0` pin is refused before building. Verified
on the Lenovo (Dec 10) with the amd64 SDK 1.0.1 image: `ble-link` on Zephyr 4.5 passes (6
jobs), its records name SDK 1.0.1 and BabbleSim is built into the environment; on Zephyr 4.2
it's refused before building. In a fresh home, `ip-ping` (unnarrowed: 71 projects) built Zephyr
4.5 in 321 s, downloading the histories into the store (3.3 GB); Zephyr 4.2 then built in 55 s
with 3,071 MB of its git objects hardlinked from the store and 9 MB of its own. End to end with
the published images declaring their SDK (embeddedcontainers/zephyr#24): in a fresh home,
`ip-ping` on Zephyr 4.5 built its environment (69 s, the store 1 GB) and passed, its build
record naming SDK 1.0.1; the same plan on Zephyr 4.2 was refused in 6 s, before any
environment was built (the image's label against `SDK_VERSION` read from the store).

### M4d · Environments (3 weeks)

[Decision 0010](decisions/0010-environments.md), D36. Framework versions pinned by the project,
kept side by side on each machine.

- Keys and locks: `zephyr:` and `esp-idf:` in plans (and `defaults.manifest` working), resolved
  once per run, the key and lock in records, the ambient environment adopted, `jigworks env
  diff`. No behaviour change for plans that name nothing.
- Several instances chosen by key: `jigworks env adopt`, shared `<home>/toolchains`, the SDK
  derived from Zephyr's `SDK_VERSION`; container runtimes mount the chosen instance.
- Instances built by Jigworks: git mirror cache, SDK and toolchains, venvs, BabbleSim, ESP-IDF;
  build locks; 90-day retention, the free-space floor, `env list` and `env prune`; `repro`
  rebuilds a missing environment.

Progress: step 1 (keys and locks) is in: plans name `zephyr:` / `esp-idf:`, runs record each
environment's key and lock and check the plan against the machine's workspace, `jigworks env
show | list | diff`, and `repro` reports environment changes. Step 2 (several environments
chosen by key) is in: `env adopt`, the build's workspace, `ZEPHYR_BASE`, BabbleSim, `IDF_PATH`
and SDK follow the chosen environment. Verified on the Lenovo (Dec 10): one run of
`ble-link`'s HR link on Zephyr 4.2 (an adopted workspace, SDK 0.17.4, its own BabbleSim) next
to the whole example on 4.5 (SDK 1.0.1), all passing; the records carry both keys and `env
diff` lists the changes. Step 3 (environments Jigworks builds) is in: building on no match,
SDK installs, venvs, BabbleSim, ESP-IDF, retention and `env prune`, and repro pinning
environments by key. Verified on the Lenovo (Dec 10): one run of `ble-link`'s HR link on
Zephyr 4.2 / SDK 0.17.2 next to the whole example on 4.5 / SDK 1.0.1, each from an environment
Jigworks built (about 110 s each, cloned from `~/zephyrproject`; SDK 0.17.2 installed), all 9
jobs passing; `repro --exact` of the 4.2 test after deleting its environment rebuilt it from
the lock (same key) and replayed exactly: same artifact, seed, outcome, measurements and
consoles. Each built Zephyr costs about 1.9 GB: `~/zephyrproject` is a shallow clone, which git
copies rather than hardlinks. What's left is step 4: container runtimes mounting the chosen
instance (done in M4c, with the shared git store) and kas (M5).

**Done when:** on the Lenovo, one run builds and tests `ble-link` on Zephyr 4.2 / SDK 0.17 and
on 4.5 / SDK 1.0.1 side by side, each from an instance Jigworks built; both records carry their
keys; `env diff` between them lists the changed projects and SDK; and `repro` of a run whose
instance was pruned rebuilds it and replays. M5's kas builds use the same store (step 4 of the
decision).

### M5 · Yocto builds, QEMU and Linux runners (3 weeks)

[Decision 0011](decisions/0011-yocto.md), D37. Steps:

1. **kas builds** on any Linux host with Docker: `system: yocto`, the kas image as runtime,
   caches and `TMPDIR`, build limits from config, the kas lock in provenance, artifacts, and
   the retry of an interrupted build. Example `examples/yocto-qemu` (core-image-minimal with
   zlib, lzo and bzip2 ptests, `qemuarm64`, wrynose), verified on homelab with `jigworks run
   --local`.
2. **QEMU boots** (headless, snapshot, staged verification) and the **ptest** runner.
3. **oeqa** (testimage).
4. **Build agents:** homelab registers as one; the Lenovo coordinator's nightly builds the
   example there and runs its QEMU tests.

**Done when:** the example's ptests pass on `qemuarm64` in the Lenovo's nightly, built on
homelab (criterion 2, QEMU half).

Progress: the example built and passed by hand on homelab (Dec 11 2026): a first build of
about 2 h 40 min on 10 CPUs (64 GB `TMPDIR`, 6 GB downloads, 4.4 GB sstate), a rebuild after a
config change in 5.5 min, boot in 15–20 s, `TOTAL: 3 FAIL: 0` (decision 0011, section 7).

Step 1 done (Dec 11 2026): `jigworks run --local` built the example on homelab in 2 min 52 s
from the hand build's sstate (3,988 of 4,006 tasks reused), with the six default artifacts and
the kas lock (three layer commits) in the record; a rerun took 40 s and gave the same artifact.

Step 2 done (Dec 11 2026): the example's `ptest` test passed on homelab with `jigworks run
--local`: boot to a shell in 16 s, then zlib (1 case), lzo (5) and bzip2 (6) in 8 min 53 s,
QEMU stopped and its boot dir removed afterwards.

Step 3 done (Dec 11 2026): the example's `oeqa` test (ping, ssh, scp, date, df) passed on
homelab with `jigworks run --local -T oeqa` in 34 s: testimage in the build's work dir and kas
image, no rebuild, five cases.

Step 4 done (Dec 11 2026): homelab runs `jigworks agent --builds yocto` as a user service and
the Lenovo coordinator polls the jigworks repo's `examples/yocto-qemu` plan, nightly only. The
first nightly run, started by hand, passed with every job on homelab: the build in 2 min 52 s
(a new work dir, from sstate), ptest (zlib 1, lzo 5, bzip2 402 cases) in 9 min, oeqa (5 cases)
in 65 s. The six artifacts came back into the Lenovo's store. Left for the done-when: the same
from the 03:00 schedule.

### M6 · Linux stations (3 weeks)

[Decision 0012](decisions/0012-linux-stations.md), D32 (amended), D38. Steps:

1. **The image:** NXP's release `imx-6.18.54-2.2.0` as a second kas build of the Yocto example
   (`imx93-11x11-lpddr4x-frdm`), NXP's EULA accepted in the build machine's config; built on
   homelab.
2. **Boot sequence and shell driver**, on fakes.
3. **The `fastboot` driver** and the FRDM-IMX93 station on the Beelink.
4. **ptest and oeqa (testexport) on the board** in a nightly.
5. **Known-good image, lease reuse, drills.**

Originally:

- `storage` driver (SDWire) and `shell` driver (SSH: commands, file transfer); a boot
  strategy state machine (off → bootloader → shell) checked by the canary.
- Diagnosers: `image_write_failed`, `bootloader_timeout`, `kernel_panic`, `login_timeout`,
  `ssh_unreachable`, all station kind (criterion 6).
- Known-good image on teardown; lease reuse (D33, criterion 7).
- Bench: the Yocto example on the FRDM-IMX93 (criterion 2, hardware half); drills.

### M7 · Gate (2 weeks)

- Each criterion run and recorded; the Zephyr soak again (criterion 8).
- Docs for each new piece on the site: ESP-IDF guide, topologies, simulation, Yocto and Linux
  stations.
- The gate review with the inspiration review for Phase 3.

---

## 4. Dependencies and parallel work

- M1 needs nothing new: the Mac builds ESP-IDF, and the bench already has ESP32-C3s.
- M2 needs the Linux host; M3–M6 need M2.
- M3 before M4: topologies and the simulated lifecycle come first, BabbleSim builds on them.
- M5 needs only the Linux host; M6 needs the Pi 4 DUT and the SDWire. M5 can run alongside
  M3–M4 if hardware is late.
- M4c needs M4b (runtimes are one kind of place) and can run alongside M5: Yocto via kas asks
  the same question, which place can run a build.
- M4d needs M4b (instances are mounted into runtimes). Its first two steps can start at once;
  M5 should follow its store and caches rather than invent its own.

## 5. Risks

| Risk | Mitigation |
| --- | --- |
| The build-system seam is shaped by ESP-IDF alone and breaks for Yocto | D24 is written with Yocto's needs listed; M5 is the test, and the seam may change then without a format change (the seam is internal) |
| ESP-IDF users expect pytest-embedded | D28's Unity helper and a porting note; revisit at the gate if users ask |
| Yocto builds are slow and large | Shared sstate and download caches on the Linux host; the example image kept small; CI runs only the QEMU half nightly, not per push |
| Simulation leaves host state behind and the next run hangs | Namespaces (D30) and verified teardown; criterion 5 is a 100-run test, not a single check |
| BabbleSim and native_sim are Linux-only | Topology and simulation tests skip on macOS with a clear reason; the Linux CI jobs cover them |
| Multi-node hardware tests hold several stations at once | Leased together or not at all; the matcher waits instead of holding a partial set |

## 6. Needs from the maintainer

| What | Needed by |
| --- | --- |
| Accept decision 0007 (ESP-IDF in scope, before Yocto) and D24–D33's defaults, or change them | M1 |
| The ESP-IDF version to support first (a v5.x release, or v6 if out) | M1 |
| An x86_64 Linux machine for the coordinator, builds and simulation (D29) | M2 |
| A second GitHub account for the live fork-PR test | M2 |
| A Linux board for M6 (D32): the FRDM-IMX93 on the Beelink, per 0012 | M6 |
| Optional: a PPK2 (Phase 2a carry-over), a second ESP32 family board (S3 or C6) | any time |
