# Jigworks: Specification

Dec 1, 2026 · @Jonathan Beri

## Summary

**Jigworks** is an open-source, purpose-built CI/CD system for embedded software, starting with Zephyr RTOS, ESP-IDF ([decision 0007](decisions/0007-esp-idf.md)) and embedded Linux built with Yocto. It is built from first principles as one small, consistent system that takes the best ideas from three established projects without depending on any of them:

- **Jumpstarter** for how hardware is reached, shared and leased.
- **OpenHTF** for how a hardware test is structured, measured and recorded.
- **Allure** for how results are reported, categorized and tracked over time.

The north star is an amalgamation of those three ideas, and other valuable ideas from other projects, under one vocabulary, one data model and one CLI, plus the orchestration layer none of them provide: plans, runs, variants and gates for CI. The POC is a single Python package with its own minimal hardware drivers, SQLite and a results directory. It needs no forge, no CI server, no Kubernetes and none of the three projects.

### Problem

General-purpose CI treats hardware as an afterthought, and the existing embedded tools each solve one slice:

- **Hardware access tools** manage boards but say little about what a good test or a good result looks like.
- **Test frameworks** structure a single hardware test well, but were built for one station and one DUT at a time, not for CI queues across many boards and commits.
- **Report tools** present results beautifully, but don't know what a board, a flash failure or a ROM regression is.

Teams glue these together with bespoke scripts, and the seams are where trust breaks: lab failures blamed on code, results without the binary or toolchain that produced them, and local runs that never match CI. Jigworks's bet is that one coherent model across all four layers is simpler to build, explain and adopt than integrating three large projects with overlapping and mismatched concepts.

## Goals, non-goals and principles

### Goals

1. **One coherent model.** Stations, tests, results and orchestration share one vocabulary and one data model, so nothing is lost at the seams.
2. **One plan, any context.** The same repo-local plan runs on a laptop, a single bench or many labs, with identical semantics.
3. **Stations as first-class resources.** Boards, probes, power and instruments are inventoried, matched by capability, leased, health-checked and quarantined.
4. **Trustworthy signal.** Diagnoses separate lab failures from code failures; flaky and infra results are shown honestly and never turn a PR red on their own.
5. **Measurements, not just pass/fail.** Tests declare what they measure, with units and limits; size, power and timing are tracked over time with regression gates.
6. **Any environment, any order the team chooses.** A test can run on the host, in an emulator or on hardware, or all three. Teams decide which variants run on which event and whether anything waits on anything else; Jigworks imposes no tiers.
7. **Grow by iteration.** Every layer starts minimal and earns features through use, keeping the system small enough for one maintainer to understand.

### Non-goals

- A general-purpose CI engine, SCM or code review tool.
- Manufacturing-line features: operator prompts, serial-number scanning, MES integration.
- Production fleet management or OTA delivery.
- A hardware product. Reference bench designs are documentation.
- Feature parity with Jumpstarter, OpenHTF or Allure. Each is the reference for its layer, not the target.
- Operating a hosted public lab. Jigworks is designed so one can be run (multi-tenant labs, approval gates for untrusted PRs, quarantine), and the intended operators are silicon vendors and board makers running public labs for their own boards. The project's own reference bench runs only Jigworks's CI and is documented so others can copy it. The project would operate a shared lab only under the rule in **Public labs** (Roadmap).

### Principles

- **First principles, borrowed words.** Design each layer from the problem; use the inspiring project's term when the meaning matches.
- **Core is a library.** Plan, scheduler, test kit and results model have no forge, CI or vendor-tool imports. Vendor specifics live in drivers and adapters.
- **Everything is a file.** Plans, inventory, test records and reports are plain files plus SQLite.
- **Local-first.** Every feature works from the CLI on one machine before it works as a service.
- **Fail safe on hardware.** Every lease ends in station teardown, whatever happens. Test teardown phases run whenever the test's setup completed; station teardown covers everything else.
- **Explicit rules over heuristics.** Validators, diagnoses, categories and gates are declared, not inferred.
- **Small surface.** A new concept is added only when an existing one can't express the need.

## Users and use cases

| User | Wants | Primary interface |
| --- | --- | --- |
| Firmware developer | Run the same tests locally that CI runs; reproduce a failure in one command | CLI |
| Lab maintainer | See station health, quarantine bad hardware, add boards without touching pipelines | CLI, inventory files, report |
| Test author | Write HIL tests with clear phases, measurements and limits | Python test kit |
| Team lead / release manager | Trust the signal; gate releases on measurements and results | Reports, gates, commit status |
| Open-source maintainer | Offer HIL on PRs without exposing the lab | Adapter + approval gate |
| Silicon vendor / board maker | Run conformance suites across many boards and releases | Multi-lab service, matrix reports |
| AI coding agent | Build, flash, test and read results through a stable API | CLI with JSON output, MCP server |
| Embedded Linux / Yocto team | Run ptest, oeqa and LTP against each image build, on QEMU and on real boards | CLI, plan |

### Representative scenarios

1. **PR check.** A push builds for three boards, runs Twister on native\_sim, then a HIL smoke test on one station per board family. Results post back as a commit status.
2. **Nightly matrix.** Every test on every matching station, with measurement trends and a flaky-test list in the report.
3. **Reproduce locally.** `jigworks repro <job-id>` flashes the same artifact to a board on the developer's desk and runs the same test.
4. **Bad hardware.** A station's canary fails twice; it is quarantined, its jobs move to a sibling, and the lab maintainer is notified.
5. **Release gate.** A tag runs the full suite plus power and size limits, signs the image and records provenance.
6. **Agentic loop.** An agent edits a driver, calls `jigworks run --json`, reads the test record and attachments, and retries, with real hardware as the oracle.

## The unified model

Jigworks has one vocabulary across five layers: orchestration, station, topology, test and report. The rule for naming: orchestration uses CI terms, the station layer uses Jumpstarter-style terms, the test layer uses OpenHTF terms, and the report layer uses Allure-style terms. A term appears in only one layer.

### Orchestration (Jigworks's own)

| Term | Meaning |
| --- | --- |
| Plan | The repo-local `jigworks.yaml`: builds, tests, requirements, limits, gates, events |
| Run | One execution of a plan for one commit and event; contains many jobs |
| Job | One unit of scheduled work: a build, or one variant of a test on one target |
| Variant | One way to run a test, naming a provider and its settings, e.g. `sim` on BabbleSim and `hw` on the lab. Its variant kind (`host`, `emulated`, `hardware`) comes from the provider and is used for filtering, never ordering |
| Needs | An optional dependency from one test on others; the only way ordering enters a run |
| Target | A Zephyr board identifier plus revision, e.g. `nrf52840dk/nrf52840@B` |
| Artifact | A content-addressed build output plus its provenance |
| Provenance | Commit, west manifest lock, SDK and tool versions, build flags, builder |
| Gate | A run-level rule over test outcomes and measurements, e.g. ROM growth under 1%. Evaluates to `passed`, `failed` or `unknown` |
| Run outcome | `passed` (every gate passed), `failed` (any gate failed), or `incomplete` (no gate failed but at least one is `unknown`, e.g. a job stayed `broken` after retries) |
| Trigger | What starts a run: manual, push, PR, tag, schedule |
| Adapter | Pushes run status out to a forge, chat or other system |

### Station layer (inspired by Jumpstarter)

| Term | Meaning |
| --- | --- |
| Lab | A set of stations at one site |
| Station | A schedulable fixture: one or more device slots plus the instruments wired to them, served by one host |
| Station agent | The process on the bench host that exposes a station's drivers (Jumpstarter calls this an exporter) |
| Device | A physical board in inventory; becomes the DUT when a test runs on it |
| Instrument | A non-DUT resource: power meter, logic analyzer, BLE peer, relay |
| Driver | Code that implements one capability: `power`, `flash`, `console`, `gpio`, `meter` |
| Label | A key-value fact used for matching, e.g. `radio=ble`; set on a station (shared by its devices) or on a device |
| Selector | A set of label constraints a test requires |
| Lease | Exclusive, time-bounded hold on a station |
| Canary | A short health check a station passes before it is leased |
| Quarantine | Station state that removes it from scheduling until requalified |

### Topology layer (Jigworks's own, informed by Renode, Containerlab and Testcontainers)

| Term | Meaning |
| --- | --- |
| Topology | The nodes a test needs, by role, and the media connecting them |
| Node | A role in a test, realized by a station or a simulated instance |
| Medium | What connects nodes: `ble`, `ieee802154`, `ip`, `ethernet`, `uart`, `wifi`, `cellular`, or none |
| Provider | What realizes a topology: `lab`, `qemu` (baseline), `native_sim`, `bsim`, `renode` |
| Instance | One simulated node process, created for one test |
| Network fixture | The provider's realization of a medium: bridges, services, shield boxes, attenuators |
| Impairment | A declared network condition: delay, jitter, loss, attenuation |
| Seed | The random seed of a simulated run, recorded for exact replay |

### Test layer (inspired by OpenHTF)

| Term | Meaning |
| --- | --- |
| DUT | The device under test within one test execution; identified by `dut_id`, a board-intrinsic ID (e.g. nRF FICR device ID, ESP32 eFuse MAC) when the flash driver can read one, otherwise the probe serial |
| Test | A named, ordered sequence of phases declared in the plan and implemented in code |
| Phase | One step of a test: a function with a result (`continue`, `stop`, `repeat`, `skip`, `fail`) |
| Setup / teardown | Phases that bracket the main phases; teardown always runs if setup succeeded |
| Checkpoint | A point that stops the test (or subtest) if earlier phases failed |
| Subtest | A named group of phases whose failure doesn't stop the others |
| Measurement | A named value a phase records, with a unit and optional dimensions |
| Validator | A rule on a measurement: range, equality, regex, percent; with optional marginal limits |
| Monitor | A background sampler that records a time-series measurement during a phase |
| Diagnosis | A structured explanation of an outcome, produced by a diagnoser (e.g. `brownout`, `flash_verify_failed`) |
| Attachment | A file attached to a phase: console log, trace, capture, core dump |
| Test record | The complete result of one test execution |

### Report layer (inspired by Allure)

| Term | Meaning |
| --- | --- |
| Status | `passed`, `failed`, `broken` (not the code's fault: station, infrastructure or test defect), `skipped` |
| Category | A named class of failures matched by rules over status, diagnoses and messages |
| History | A test's outcomes and measurements across past runs, keyed by its history key (see Results tree) |
| Flaky | A test that both failed and passed on the same artifact and variant, across `retries` or recent runs. Station-caused `broken` attempts never make a test flaky |
| Known issue | A failure linked to a tracked bug, shown but not counted against the run |
| Environment | Facts about where the run happened: lab, station, toolchain, host |
| Owner, severity | Labels on tests for routing and prioritizing failures |
| Report | The generated human view of runs, tests, history, trends and stations |

`broken` versus `failed` is the key report distinction: `broken` means the station, the infrastructure or the test itself failed, `failed` means the code did. Diagnoses decide which one applies. This narrows Allure's meaning, where `broken` is any unexpected error rather than an assertion failure; Jigworks keeps the word because the intent (the result says nothing about the code) is the same, and the concept-mapping page notes the difference.

## Architecture

The system is a core that orchestrates, plus three layers it owns end to end: the station agent (hardware), the test runner and test kit (execution and measurement), and the report generator (presentation and history). In the POC everything runs in one process on one machine; at scale each part becomes its own service without changing the interfaces.

&#91;embedded content: Jigworks architecture · core plus station, test and report layers\]

### Components

| Component | Layer | Responsibility | POC form | Full form |
| --- | --- | --- | --- | --- |
| Plan compiler | Orchestration | Parse and validate the plan, expand matrices, emit the job graph | Python module | Same, plus published JSON Schema |
| Scheduler | Orchestration | Queue jobs, match selectors to stations, issue leases, priorities | SQLite table in the daemon | Coordinator service, multi-lab |
| Gates and health | Orchestration | Canaries, quarantine, gate evaluation | Inline rules | Pluggable policies per project and lab |
| Build workers | Orchestration | `west build` in a pinned toolchain, publish artifacts | Local subprocess or container | Stateless pool with remote cache |
| Station agent | Station | Expose a station's drivers; hold the lease; run teardown | In-process (local mode) | Daemon per bench host, network API |
| Test runner + test kit | Test | Run phases, collect measurements, apply validators, run diagnosers, write test records | Python library + runner, Twister bridge | Same, plus pytest bridge |
| Artifact store | Orchestration | Content-addressed binaries and provenance | Directory | S3-compatible storage |
| Test records | Test / Report | Runs, jobs, test records, measurements, station history | SQLite + `results/` tree | PostgreSQL index + object storage |
| Report | Report | Static report, history, categories, trends; status to adapters | Static HTML generator | Live dashboard + API, static export kept |
| Triggers, adapters | Orchestration | Start runs; publish status | git poller | Webhooks, schedules, forge and chat adapters |

### Interfaces

- **Plan → job graph:** a versioned JSON document.
- **Scheduler ↔ workers:** pull model with lease tokens and heartbeats; a missed heartbeat returns the job to the queue and triggers teardown.
- **Test runner ↔ station agent:** a `Station` handle exposing typed drivers. Local mode calls them in-process; remote mode calls the same methods over HTTP, with streams over WebSocket.
- **Test runner → records:** one test record per test job attempt, written as JSON beside its attachments. Build jobs write a build record with the same shape (provenance, artifacts, and `rom_bytes`, `ram_bytes`, `build_time` as measurements of a phase named `build`).
- **Records → report:** the report reads only the records and the index, never workers or stations.

## Plan spec format

The plan is the public contract between a project and Jigworks. It lives at the repo root as `jigworks.yaml`, declares what to build, which tests to run and what hardware they need, and never names a specific lab, station or serial number.

### Design rules

- **Declarative.** No scripting in the plan. Logic lives in test code.
- **Versioned.** `schema_version` is required; breaking changes ship a migration command.
- **Zephyr-native, not Zephyr-only.** Builds default to `west`; `build.command` covers other build systems.
- **Requirements, not resources.** Tests ask for capabilities with selectors; the scheduler picks stations.
- **Limits: defaults in the test, overrides in the plan.** A test declares each measurement, its unit and an optional default limit, so it stays self-contained. The plan may override limits per test, target or variant, where changes are reviewable as one-line diffs. Each test record notes which source applied, and `jigworks check` flags plan limits on measurements the test doesn't declare or with mismatched units.
- **Published schema.** A JSON Schema generated from the model serves editors and tools.

**Format.** Plans and inventory are YAML 1.2 (parsed with `ruamel.yaml` in safe 1.2 mode, never a YAML 1.1 loader), validated against the published JSON Schema. To avoid YAML's typing traps, version-like and numeric-looking strings are quoted, anchors and aliases are not allowed in plans, and `jigworks check` rejects ambiguous scalars such as `yes`, `no`, `on` and `off`. For the same reason the event section is named `events`, not `on`.

### Example

```yaml
schema_version: "1"
name: sensor-app

defaults:
  toolchain: "zephyr-sdk@0.17.4"
  manifest: west.yml
  timeout: 10m

builds:
  - id: app
    source: app
    targets: [nrf52840dk/nrf52840, esp32s3_devkitc/esp32s3/procpu, qemu_cortex_m3, native_sim]
    artifacts: [zephyr/zephyr.elf, zephyr/zephyr.hex, zephyr/zephyr.map]

tests:
  - id: unit
    runner: twister
    args: ["-T", tests/unit]
    variants:
      host: { provider: native_sim, target: native_sim }

  - id: smoke
    build: app
    runner: jigworks                # the native test kit
    entry: tests/hil/smoke.py:test
    owner: firmware-team
    severity: critical
    variants:
      emu: { provider: qemu, target: qemu_cortex_m3 }
      hw:
        provider: lab
        requires: { board: nrf52840dk, rev: ">=B" }

  - id: ble-power                   # hardware only
    build: app
    runner: jigworks
    entry: tests/hil/ble_power.py:ble_power
    needs: [smoke]                  # optional: this team's choice
    variants:
      hw:
        provider: lab
        requires: { board: nrf52840dk, radio: ble, meter: current }
    limits:                         # visible in review; applied as validators
      idle_current: { max: 15uA, marginal_max: 12uA }
      pair_time: { max: 2s }

gates:
  - id: rom-growth
    measurement: build.rom_bytes
    targets: [nrf52840dk/nrf52840, esp32s3_devkitc/esp32s3/procpu]
    rule: "delta_pct <= 1.0"        # vs. the baseline, per target
  - id: must-pass
    tests: [unit, smoke]            # only the variants the event selected
    rule: passed                    # broken = unknown, not failed

events:
  pr:
    run: [unit, "smoke:emu"]        # this team keeps PRs off hardware
    fail_fast: true
  push:
    branches: [main]
    run: [unit, smoke, ble-power]   # both smoke variants; ble-power needs smoke
  nightly:
    cron: "0 3 * * *"               # run omitted: every test, every variant
```

### Field reference (v1)

| Section | Key fields | Notes |
| --- | --- | --- |
| top level | `schema_version`, `name`, `include` | `include` pulls shared fragments from a path or pinned git ref |
| `defaults` | `toolchain`, `manifest`, `timeout`, `env` | Inherited by builds and tests |
| `builds[]` | `id`, `source`, `targets`, `extra_args`, `snippets`, `artifacts`, `command` | One job per target; built-in measurements `rom_bytes`, `ram_bytes`, `build_time` |
| `tests[]` | `id`, `build`, `runner`, `entry`/`args`, `topology`, `variants`, `needs`, `targets`, `timeout`, `retries`, `owner`, `severity` | Runners: `jigworks`, `twister`, `pytest`, `command`. Each variant names a `provider` plus its settings (`requires` for `lab`, `target` for `qemu`, `seed` for `bsim`) |
| `tests[].limits` | measurement name → `min`, `max`, `marginal_min`, `marginal_max`, `equals`, `regex` | Units parsed from values (`15uA`, `2s`) |
| `gates[]` | `id`, `measurement` or `tests`, `targets`, `rule`, `baseline` | Tiny expression grammar, not a language. See Gate evaluation |
| `events.<event>` | `branches`, `tags`, `cron`, `run`, `targets`, `fail_fast` | Built-in events: `push`, `pr`, `tag`, `manual`. Any other name is a scheduled event and requires `cron` (e.g. `nightly`, `weekly-soak`). `run` lists tests or `test:variant`; omitted means every test and variant |

### Selectors

A selector is a map of label to constraint: an exact value, a set (`["a", "b"]`), a revision comparison (`">=B"`) or presence (`true`). All keys must match one device, using the device's labels merged over its station's labels. Revision comparison orders single letters alphabetically and numeric or dotted revisions numerically; mixing schemes for one board is a `jigworks check` error. Multi-node topologies declare the `lab` variant's `requires` as a list with one entry per node role (`- { role: central, ... }`), and the test kit addresses each node by role.

**Build targets for hardware variants.** A `lab` variant usually names no target. When the plan is compiled, it expands to one job per build target for which at least one inventory device has a matching `target` and satisfies the selector. A `lab` variant that matches no build target is a `jigworks check` error. Setting `target` on the variant (or `targets` on the test) narrows the expansion.

## Station layer: stations, drivers and leases

The station layer is Jigworks's own small hardware-access system, modelled on Jumpstarter's ideas: a host-side agent, drivers per capability, labels and leases, and one API for people, CI and agents. It wraps proven command-line tools rather than reimplementing probes.

### Stations as code

The lab is described in an inventory directory owned by whoever runs the hardware. Projects never reference it; the scheduler joins plan and inventory at run time.

```yaml
# lab/stations.yaml
lab: oakland-bench

stations:
  - id: nrf52-a
    host: bench-pi-1
    labels: { board: nrf52840dk, rev: "B", radio: ble, meter: current }
    canary: { image: canaries/nrf52840dk.hex, expect: "canary ok" }
    devices:
      - role: dut
        target: nrf52840dk/nrf52840
        serial: "000683123456"         # probe serial, used by drivers
        flash: { driver: west, runner: nrfutil }
        console:
          driver: serial
          port: /dev/serial/by-id/usb-SEGGER_J-Link_000683123456-if00
          baud: 115200
        power: { driver: uhubctl, hub: "1-1", port: 3 }
    instruments:
      - id: ppk2-a
        kind: meter
        driver: ppk2
        wired_to: dut
```

### Drivers

A driver implements one capability with a small, typed interface. POC drivers shell out to standard tools; each driver is a few hundred lines at most.

| Capability | Interface | POC drivers | Later |
| --- | --- | --- | --- |
| `power` | `on()`, `off()`, `cycle()` | `uhubctl` (per-port USB power), `none` | GPIO relay, network PDU, programmable supply |
| `flash` | `flash(artifact)`, `erase()`, `reset()`, `device_id()` | `west` (wraps `west flash` runners; nrfutil/jlink for Nordic DKs), `pyocd`, `openocd`, `esptool` | J-Link Commander, picotool |
| `console` | `open()` → stream, `expect(pattern, timeout)`, `send(bytes)` | `serial` (pyserial), RTT via pyOCD | Network serial, multiplexed console |
| `gpio` | `set()`, `get()`, `wait_edge()` | `libgpiod` on the bench host | I2C/SPI stimulus, USB GPIO adapters |
| `meter` | `sample(rate, duration)` → series | (Phase 2a) | PPK2, Joulescope, scope via SCPI |
| storage | write(image), select(host \| dut) | (Phase 2b) | SD-card mux, USB mass storage, fastboot, uuu |
| shell | run(cmd), put(file), get(file) | (Phase 2b) | SSH, serial login shell |
| `ble_peer` | `advertise()`, `connect(addr)`, `pair()`, `inject(fault)` | (Phase 2b) | Bumble host on a USB controller dongle |

All console output and driver actions are timestamped and attached to the test record automatically.

### Station agent

- **Local mode (POC):** drivers are called in-process by the test runner. No daemon on the bench, no network.
- **Remote mode (Phase 2a):** a small daemon on each bench host exposes its stations' drivers over plain HTTP, authenticated with a lease token. Consoles, meter samples and heartbeats stream over WebSocket. The contract is typed: an OpenAPI document for calls and a JSON Schema per stream message, generated from the same Python models as the rest of Jigworks. Any agent can be inspected with `curl` or a browser; a stream that needs more throughput can switch to a binary encoding on the same WebSocket.
- The `Station` handle the test kit receives is identical in both modes.

### Station states

| State | Schedulable | Entered when | Leaves when |
| --- | --- | --- | --- |
| `ready` | Yes | Canary passes; maintainer adds it | Leased (→ `leased`), canary fails (→ `suspect`), or drained |
| `leased` | No | Scheduler grants a lease | The job ends or the lease is revoked (→ `resetting`) |
| `resetting` | No | Station teardown running | Verified reset (→ `ready`) or failure (→ `suspect`) |
| `suspect` | No | One `broken` outcome with a `station` diagnosis, or failed reset | Canary passes (→ `ready`) or fails (→ `quarantined`) |
| `quarantined` | No | Repeated station diagnoses or two consecutive failed canaries | `jigworks lab requalify` passes |
| `drained` | No | Maintainer takes it offline | Maintainer returns it |

A station entering `suspect` gets a canary job queued at `background` priority right away; that canary bypasses normal matching, which only considers `ready` stations.

### Leases

- A lease holds one station (or a set, for multi-DUT tests) for one job, with a TTL and a heartbeat every 15 seconds; no heartbeat for 60 seconds revokes it.
- Every lease ends in **station teardown**: stop captures, power off or reset to a known image, release handles, record the outcome, move the station to `resetting`.
- Interactive leases (`jigworks lab lease`) let a person hold a station for debugging with a hard maximum and a visible owner.
- **One owner per station at a time.** Whatever process drives a station's drivers first takes an OS file lock on that station (`flock` on a per-station lock file on the bench host). If a daemon is running on the machine, `jigworks run` doesn't drive hardware itself: it submits the run to the daemon at `interactive` priority and streams the output, so the daemon stays the only writer to the index. With no daemon, `jigworks run` is the only writer, and the lock keeps a daemon started later off its stations.

## Scheduling, health and diagnoses

The scheduler keeps scarce stations busy with work that deserves them and never hands a job a station it can't trust. Diagnoses, borrowed from OpenHTF, are what connect a test's outcome to the station's health.

### Matching

1. Filter stations by state `ready` and by every label in the job's selector.
2. For multi-DUT jobs, find a station (or set) that satisfies every role.
3. Prefer the best recent health score, then least recently used, to spread wear and surface bad hardware early.
4. If no station in inventory could ever match, fail the job at once as `unschedulable` rather than queueing forever.

### Priorities

| Class | Priority | Example |
| --- | --- | --- |
| `release` | 100 | Tags, release branches |
| `interactive` | 80 | `jigworks run` by a person, agent loops |
| `pr` | 50 | PR and push checks |
| `nightly` | 20 | Full matrices |
| `background` | 10 | Requalification, soak tests |

FIFO with aging within a class. Fair share per tenant and opt-in preemption arrive with the multi-lab service.

### Diagnoses

A **diagnoser** is a function that looks at a phase or a whole test record and emits zero or more diagnoses. Each diagnosis has a code, a **kind** and a message:

| Kind | Meaning | Effect on status | Effect on station |
| --- | --- | --- | --- |
| `station` | The hardware or lab failed: flash error, no console, brownout, lease lost | `broken` | Counts against health; may move to `suspect` |
| `code` | The firmware or test failed on a healthy station | `failed` | None |
| `test` | The test itself is wrong: bad fixture, invalid limit, unknown driver call | `broken` | None |
| `info` | Extra context, no change | unchanged | None |

Jigworks ships built-in diagnosers for the common station failures (flash failed, boot banner missing, console silent, reset failed, lease revoked). Projects add their own in test code, e.g. one that reads a fault dump and diagnoses `hardfault_in_ble_stack` as a `code` failure.

### Health and quarantine

- **Canary:** flash the station's known image (`canary.image` in the inventory) and expect its banner (`canary.expect`). Runs before a lease when the station has been idle more than N minutes, and as a background job when the station turns `suspect`. Typically 10 to 30 seconds.
- **Health score:** an exponentially weighted rate of `station` diagnoses over recent jobs.
- **Quarantine:** two consecutive canary failures, or a station-diagnosis rate above a threshold, quarantines the station and notifies the lab maintainer.
- **Requalification:** `jigworks lab requalify <station>` runs repeated flash, power-cycle and canary cycles that must all pass before a station returns to `ready`.

### Retries

- A `broken` job with a `station` diagnosis is retried on a different matching station, within a retry budget. If no other station matches, the retry waits for the same station to pass its canary; if that doesn't happen before the job's timeout, the job stays `broken`.
- A `failed` job is not retried unless the test sets `retries`; if it then passes on the same artifact, its status is `passed` with a **flaky** flag.
- A job's status is the status of its last attempt. Every attempt keeps its own record.
- If retries are exhausted on `broken`, the job stays `broken` and gates treat it as unknown, not failed. **A lab failure never turns a PR red on its own.**

### Gate evaluation

- **Scope.** A `tests` gate considers only the variants the event selected; a listed test with no selected variant is a `jigworks check` error for that event. A `measurement` gate applies per target, limited to `targets` when set.
- **Result.** A gate is `failed` if any job in scope failed or any value breaks the rule, `unknown` if none failed but any job in scope is `broken` or never ran, and otherwise `passed`. Known issues are excluded.
- **Baseline.** For `pr`, the baseline is the last completed run on the merge-base commit; for `push`, the last completed run on the same branch; `baseline` overrides either. With no baseline, a delta rule is `passed` with a `no_baseline` note, so a new project isn't blocked.
- **Run outcome and forge status.** A run is `failed` if any gate failed, `incomplete` if any gate is `unknown`, and otherwise `passed`. Adapters publish `failed` as failure, `passed` as success, and `incomplete` as **pending** with a "lab failure, re-run needed" message. A PR is never red because of the lab, and untested code can't merge until a re-run or an explicit override.
- **Overrides.** `jigworks override <run-id> --reason R` accepts an `incomplete` run as passed. Any maintainer of the project may override, and the reason is required. An override is allowed only when every non-passing job in scope is `broken` with a `station` diagnosis: a `test`-kind diagnosis is a real defect and can't be overridden. The override is recorded in the run with who and why, and adapters publish it as success with "overridden by <who>: <reason>". Once roles exist (Phase 3), who may override is a per-project policy: `maintainer` by default, `lab-admin` as an option.

## Test layer: phases, measurements, execution and variants

The test layer is a small Python **test kit**, modelled on OpenHTF's structure but built for CI: many runs, many stations, results compared over time. Tests are plain Python; the kit supplies the station handle, phases, measurements and the record.

### Test kit

```python
from jigworks import test, phase, measures, Measurement, units


@phase(kind="setup")
def flash_and_boot(t):
    t.dut.power.cycle()
    t.dut.flash(t.artifact)
    t.dut.console.expect(r"\*\*\* Booting Zephyr", timeout="5s")


@phase
@measures(Measurement("pair_time").with_unit(units.SECOND))
def pair(t):
    con = t.dut.console
    con.send(b"ble pair\n")  # pairs with the bench's BLE peer instrument
    con.expect("Connected", timeout="10s")
    t.measure("pair_time", con.matched_at - con.sent_at)  # stamped next to the board


@phase
@measures(Measurement("idle_current").with_unit(units.MICROAMP))
def idle_power(t):
    series = t.meter.sample(rate="10kHz", duration="5s")  # attached automatically
    t.measure("idle_current", series.mean())


@phase(kind="teardown")
def power_off(t):
    t.dut.power.off()


ble_power = test("ble-power", phases=[flash_and_boot, pair, idle_power, power_off])
```

| Concept | Behavior |
| --- | --- |
| Phase result | `continue`, `stop`, `repeat` (bounded), `skip`, `fail` |
| Setup / teardown | Teardown phases run whenever setup completed, even after failures or timeouts |
| Checkpoint | `checkpoint()` in the phase list stops the test if any earlier phase failed |
| Subtest | `subtest("wifi", [...])` reports independently; its failure doesn't stop the rest |
| Measurement | Name, unit, optional dimensions; unset declared measurements fail the phase (`failed`, as in OpenHTF). Values are stored in the unit's SI base (A, s, B) with the declared unit kept for display, so a unit change never breaks a trend |
| Validator | `in_range`, `equals`, `matches`, `within_pct`, or a callable; marginal limits produce `passed` with a marginal flag |
| Limits from the plan | `limits` in `jigworks.yaml` override the test's default limits on matching measurements, per target or variant if needed |
| Monitor | `@monitors("vbus", fn, period="100ms")` samples during a phase into a time-series measurement |
| Attachment | `t.attach(name, path_or_bytes, mime)`; console logs and driver actions are attached by default |
| Diagnoser | `@diagnoses(fn)` on a phase or test; see Scheduling, health and diagnoses |

### Other runners

Not every test needs the kit. Each runner produces the same test record:

- **Twister:** Jigworks passes `--device-testing` with a hardware map generated from the leased station and converts Twister's JSON report into a test record (Twister suites become groups and test cases become cases in the results tree). Twister builds and flashes for itself, so it is an explicit exception to two rules. First, its binaries are hashed into the artifact store after the build, but they aren't the plan's `builds`. Second, flashing goes through Twister's `west flash` runner rather than Jigworks's flash driver, so driver guardrails don't apply and driver actions aren't logged. Twister hardware variants are therefore allowed only on `trusted` runs.
- **pytest:** a thin plugin provides `station`, `dut` and `measure` fixtures and writes a test record.
- **command:** any command that writes JUnit XML to `$JIGWORKS_OUT`; measurements optional via a `measurements.json` sidecar.

### Variants and ordering

Jigworks imposes no order between environments. A test declares one or more **variants**, each naming a provider, and the team decides which variants run on which event and whether anything waits on anything else.

| Rule | Behavior |
| --- | --- |
| Default | Every selected job runs in parallel, as stations and workers allow |
| `needs` | A test waits until the listed tests (each of their selected variants) pass. If any of them ends `failed` or `broken`, the dependent jobs are `skipped` with reason `needs_not_met`. An event that selects a test without the tests it needs is a `jigworks check` error: dependencies are never pulled in or ignored silently. A plain dependency graph the team owns |
| Event selection | `events.<event>.run` lists tests or `test:variant`; omitted means every test and variant |
| `fail_fast` | Opt-in per event: once any job fails, queued jobs in the run are cancelled |
| Queue hint | When resources are free, the scheduler may start cheaper jobs first; it never holds a job back for that |

Each variant has a **variant kind** derived from its provider. It drives filtering (`jigworks run --only hardware`) and reporting, never ordering. (The report's *environment* is a different thing: facts about where a run happened.)

| Variant kind | Providers | Needs a station |
| --- | --- | --- |
| `host` | `native_sim`, `bsim`, plain host tests | No |
| `emulated` | `qemu`, `renode` | No |
| `hardware` | `lab` | Yes |

A test with only a `hw` variant goes straight to hardware. A team that wants "software before boards" writes that as `needs` or as event selection; it is a workflow choice, not a rule.

### Run lifecycle

1. **Resolve.** Pin the commit, resolve includes, validate the plan, lock the west manifest, verify and record toolchain versions. In the POC Jigworks checks that the installed toolchain matches `toolchain` and fails the run if it doesn't; it doesn't install toolchains. `toolchain` may instead name a container image pinned by digest (`image@sha256:...`), which is what makes `repro` able to recreate it.
2. **Compile.** Expand the builds, tests and variants the event selects into a job graph (hardware variants expand per matching build target; see Selectors). Edges come only from the builds a test uses and from `needs`.
3. **Build.** Build in a pinned toolchain; hash artifacts; record provenance; measure ROM, RAM and build time.
4. **Run.** Dispatch every job whose inputs are ready. `host` and `emulated` variants go to any worker. `hardware` variants lease a station, run the canary if needed, run the test's phases, write the test record and run station teardown.
5. **Diagnose and retry.** Apply diagnosers; retry `broken` jobs on another station.
6. **Gate.** Evaluate gates against records and the base-branch baseline.
7. **Report.** Update history, regenerate the report, notify adapters.

### Reproducing a job

`jigworks repro <job-id>` (Phase 2a) fetches the artifact and provenance, recreates the toolchain, and reruns the same test against a local station or a leased one. Every failed record includes this command. In the POC, each job's `repro.sh` instead holds the equivalent `jigworks run` invocation (commit, test, variant, target and station), which reproduces the job on a machine with the same toolchain.

## Topologies and simulation

A test asks for a **topology**, not a station: the nodes it needs, by role, and the media that connect them. A **provider** realizes the topology, either by leasing physical stations or by starting simulated instances. Test code only addresses nodes by role, so the same test can have a simulated variant and a hardware variant.

&#91;embedded content: topology realized by a simulation provider and the lab provider\]

### Concepts

| Term | Meaning |
| --- | --- |
| Node | A role in a test (`dut`, `central`, `peripheral`, `gateway`); exposes the same `Station`-style handle with power, flash, console and I/O drivers. `t.dut` is the node with role `dut`, or the only node; other nodes are `t.node("<role>")` |
| Medium | What connects nodes: `ble`, `ieee802154`, `ethernet`, `ip`, `uart`, `wifi`, `cellular`, or none. A topology has at most one medium |
| Topology | Named nodes and media, declared once in the plan and reused across variants |
| Provider | What realizes a topology: `lab` (lease stations and fixtures), `qemu`, `native_sim`, `bsim`, `renode` |
| Instance | One running simulated node: a process with a console, created for one test and destroyed after |
| Seed | The random seed a simulation runs with; recorded so a simulated failure can be replayed exactly |

Stations stay what they were: scarce physical fixtures in inventory. Simulated instances are never inventoried or leased; they are created from the topology, so the scheduler only needs worker capacity for them.

### Providers

| Provider | Nodes are | Media | Status |
| --- | --- | --- | --- |
| `qemu` | QEMU processes running `qemu_*` targets | none, `ethernet`/`ip` via TAP bridge or QEMU socket networking, `uart` via chardev | **Baseline.** Always available; POC (single node) |
| `native_sim` | Native Linux executables | `ip` via TAP or the host stack | POC: single node with no medium, Twister runner only. Phase 2b: test kit and `ip` |
| `bsim` | `*_bsim` executables (e.g. `nrf52_bsim`) attached to a BabbleSim PHY | `ble`, `ieee802154` | Phase 2b |
| `renode` | Renode machines running the real board image | Renode wireless and Ethernet media | Phase 3 |
| `lab` | Leased physical stations | Physical fixtures: shield boxes, switches, access points | POC (single node) |

QEMU is the baseline because every Zephyr developer can run it and it needs nothing but the SDK. Its limit is that QEMU targets are separate boards (`qemu_cortex_m3`, `qemu_x86`, `qemu_riscv32`), not the boards tested in hardware. Each provider therefore declares which targets it can realize, and a plan maps a topology's nodes to targets per provider. Renode is the path to running the exact hardware image in simulation.

### Plan additions

```yaml
topologies:
  ble-pair:
    medium: { kind: ble }
    nodes:
      - { role: central, build: central }
      - { role: peripheral, build: peripheral }

tests:
  - id: ble-connect
    topology: ble-pair
    entry: tests/ble_connect.py:test
    variants:
      sim:
        provider: bsim
        target: nrf52_bsim
        seed: 42
        sim_length: 20s
      hw:
        provider: lab
        requires:                   # one entry per node role
          - { role: central, board: nrf52840dk, rf: shielded }
          - { role: peripheral, board: nrf52840dk, rf: shielded }
```

A single-node test with no `topology` gets an implicit one-node topology named `dut`, so existing plans keep working.

Each node may also name its own `provider`, which overrides the variant's provider for that node. This is reserved for mixed topologies (see below): `jigworks check` rejects a per-node `provider` until Phase 3, so plans can't depend on it yet, but no schema change is needed later.

A variant may override parts of its topology, currently only `impairments`. Running the same test clean on PRs and impaired nightly is two variants (e.g. `sim` and `sim-lossy`) selected by different events; events never change how a test runs.

### Simulated topology lifecycle

The same setup, health, teardown and diagnosis rules as hardware, applied to processes:

1. **Allocate.** Unique simulation id and working directory; choose and record the seed.
2. **Start media first.** e.g. the BabbleSim PHY with device count and simulated duration, or a TAP bridge with impairments.
3. **Start nodes.** One process per node, console captured and attached, all in one process group.
4. **Health check.** Every node reaches its boot banner and the medium reports all nodes attached within a timeout; otherwise `broken` with a `sim_setup_failed` diagnosis.
5. **Run phases.** The test addresses nodes by role.
6. **Teardown, always.** Kill the process group, then remove FIFOs, shared memory, TAP devices and the working directory. A leftover BabbleSim FIFO is a classic cause of the next run hanging, so teardown verifies cleanup and diagnoses `sim_cleanup_failed` if it can't.

### Scheduling simulated topologies

- Simulated instances consume **worker slots** (CPU and memory), declared per provider, instead of leases.
- A topology whose medium needs shared host resources (BabbleSim FIFOs, a TAP bridge) is placed with **all nodes on one worker**.
- Simulation failures follow the same diagnosis kinds: an environment failure in setup or teardown is `station` kind and makes the job `broken`; a failure inside the simulated firmware is `code`. With no station involved, `station`-kind diagnoses count against the **worker's** health score, and a worker over the threshold is drained from simulated work and its operator notified, the same rule as for stations.

### Determinism and reproduction

BabbleSim and native\_sim with no host networking run on simulated time, so a run with the same artifacts and seed should replay exactly. QEMU and Renode are close to deterministic when run with fixed instruction counting. Any topology attached to host networking (TAP, bridges, real services) is not deterministic and is recorded as such. The test record stores provider, versions and seed, and `jigworks repro` reuses them. A deterministic simulated test that fails differently under `repro` is flagged as a simulator or test problem.

### Mixed topologies

A mixed topology has a real board talking to simulated peers. Jigworks handles it per medium:

- **IP and Ethernet (Phase 3).** A leased station's port on the lab VLAN is bridged to a TAP device on the worker running the simulated nodes, e.g. a real device talking to a simulated gateway or cloud service. Nodes name their own `provider`. The scheduler co-locates the simulated nodes on a worker with a link to that lab network, and the fixture lifecycle (baseline check, recorded conditions, verified teardown) applies to the bridge as to any network fixture. Such runs are not deterministic and are recorded as such.
- **BLE: a scriptable peer instrument, not co-simulation.** A real board's simulated BLE peer is a Bumble host driving a real USB controller dongle on the station. It is modelled as a station instrument (`kind: ble_peer`) with a driver, so the test kit scripts it like any other instrument and it can inject errors a normal stack can't.
- **Out of scope: co-simulation across simulators and real radios.** Examples are bridging BabbleSim to real hardware, or 802.15.4 between a real board and a simulated mesh. Thread tests with real boards use real peers or a border-router instrument.

## Networks

A network is the medium of a topology, and it gets the same treatment as a station: declared, set up before the test, health-checked, torn down after, and diagnosed when it fails. Networks are where most "works on my desk" failures hide, so the conditions a test ran under are recorded as carefully as the firmware it ran.

### Network fixtures

A **network fixture** is the provider-specific realization of a medium. It owns the links between nodes, any services the test needs on the network, and any **impairments** applied to it.

| Medium | Simulated fixture | Physical fixture |
| --- | --- | --- |
| `ip` / `ethernet` | TAP devices on a Linux bridge, impairments with `tc`/netem; optional network namespace per test | Managed switch port or VLAN per lease; impairment box or a Linux bridge host in line |
| `ble` | BabbleSim 2.4 GHz PHY | RF shield box; programmable attenuator between nodes |
| `ieee802154` (Thread) | BabbleSim 802.15.4 PHY; later OTNS-style mesh topologies | Shield box with attenuators; border router as an instrument |
| `wifi` | (no good simulator baseline; out of scope until one is chosen) | Dedicated access point configured per lease; shield box |
| `cellular` | (out of scope) | Callbox or carrier test SIMs; later |

### Declaring a network

```yaml
topologies:
  sensor-to-cloud:
    nodes:
      - { role: device, build: app }
      - { role: gateway, build: gateway }
    medium:
      kind: ip
      services: [coap-echo, dns]        # containers started on the fixture
      impairments:
        - { link: device-gateway, delay: 80ms, jitter: 20ms, loss: "2%" }
```

- **Services** are small containers (an echo server, a CoAP or MQTT broker, a DNS resolver) started inside the fixture, modelled on Testcontainers: started before nodes, health-checked, destroyed at teardown.
- **Impairments** are part of the topology, and a variant can override them, so the same test can run clean on PRs and impaired nightly through two variants selected by different events.
- Tests can change impairments mid-phase (`t.network.impair("device-gateway", loss="20%")`) to test recovery, in the style of Toxiproxy.

### Lifecycle

1. **Create** the fixture: bridge and TAP devices or namespace (simulated), or lease the physical fixture and apply its configuration (VLAN, AP settings, attenuator levels).
2. **Start services** and wait for their health checks.
3. **Baseline check** before any node starts: link up, reachability between endpoints, and for physical RF a quick RSSI or throughput sample. A failed baseline is `broken` with a `network_baseline_failed` diagnosis, never a test failure.
4. **Attach nodes** and run the test.
5. **Record conditions:** applied impairments, measured latency, loss and RSSI become measurements in the test record.
6. **Teardown, always:** remove impairments, stop services, delete TAP devices, bridges and namespaces, or return the physical fixture to its default configuration. Verify cleanup; leftover TAP devices or `tc` rules are diagnosed as `network_cleanup_failed`.

### Flakiness and diagnoses

| Diagnosis | Kind | Typical cause |
| --- | --- | --- |
| `network_baseline_failed` | `station` | AP down, switch port dead, attenuator unreachable, bridge not up |
| `network_service_failed` | `station` | Broker or echo container didn't start or became unhealthy |
| `network_cleanup_failed` | `station` | Leftover TAP, bridge, namespace or `tc` rule |
| `rf_environment_noisy` | `station` | Baseline RSSI or noise floor outside the fixture's expected range |
| `network_timeout_under_impairment` | `code` | The firmware failed to recover under declared impairment |

Because conditions are recorded, the report can separate "fails only at 2% loss" from "fails on a clean link", and flaky detection compares like with like.

### Phasing

- **POC:** none beyond what a single QEMU node needs for console access.
- **Phase 2b:** simulated `ip` fixtures (TAP, bridge, netem, services) and BabbleSim `ble` and `ieee802154`.
- **Phase 3:** physical fixtures as leasable lab resources: shield boxes, attenuators, switch VLANs, access points.

## Linux and Yocto targets

Embedded Linux devices are first-class targets alongside Zephyr. The model doesn't change (plans, variants, topologies, stations, test records), but builds, artifacts, provisioning and runners do.

| Concern | Zephyr | Linux / Yocto |
| --- | --- | --- |
| Build | `west build` | `bitbake`, normally through a `kas` config with pinned layer revisions |
| Artifacts | `zephyr.elf`, `.hex`, `.bin`, `.map` | Disk image (`.wic`), kernel, device tree, rootfs, bootloader, image manifest, SBOM |
| Provenance | West manifest lock, SDK version | Layers and revisions, `MACHINE`, `DISTRO`, image recipe, kas lock |
| Provisioning | SWD/JTAG or serial flasher | SD-card mux, USB mass storage, `fastboot` or `uuu`, or network boot (TFTP + NFS) |
| Boot verification | Console banner | Bootloader prompt, then kernel and login prompt or a systemd target, each with a timeout |
| Test access | Console | Console plus SSH: commands and file transfer once booted |
| Runners | Twister, test kit | ptest, oeqa (`testimage`), LTP, kselftest, test kit over SSH |
| Simulation | QEMU `qemu_*` boards, native\_sim, bsim | QEMU for Yocto `qemu*` machines, through the same `qemu` provider |

### Plan additions

```yaml
builds:
  - id: gateway-image
    system: yocto
    kas: kas/gateway.yml
    machine: raspberrypi4-64
    image: core-image-gateway
    artifacts: ["*.wic.bz2", "*.manifest", "*.spdx.tar.zst"]

tests:
  - id: ptest
    build: gateway-image
    runner: ptest
    packages: [openssl, glib-2.0]
    variants:
      emu: { provider: qemu, machine: qemuarm64 }
      hw:
        provider: lab
        requires: { board: rpi4, storage: sdmux }
```

### Station and lifecycle differences

- **Two more driver capabilities:** `storage` writes an image to the boot medium, and `shell` runs commands and moves files over SSH once the board has booted.
- **Boot strategies:** a Labgrid-style state machine (off → bootloader → shell) defines how a station reaches a usable state, and the canary checks each step.
- **Known-good image on teardown:** when a test may have changed the rootfs, teardown reflashes or reverts to a recovery image before the station returns to `ready`.
- **Built-in diagnosers:** `image_write_failed`, `bootloader_timeout`, `kernel_panic`, `login_timeout`, `ssh_unreachable`. All are station kind, so the job is `broken`, not `failed`.
- **Lease reuse:** provisioning a full image takes minutes, not seconds, so Linux stations default to longer lease TTLs. A test may opt in with `share_lease: true`. The scheduler can then run consecutive jobs with the same image, all opted in, on one lease, with a reboot between them instead of a reflash; full station teardown runs when the lease ends. Lease reuse is never used for `untrusted` runs, since it weakens the station-poisoning control.

### Phasing

- **POC:** Zephyr only.
- **Phase 2b:** Yocto builds through kas; QEMU and SD-mux stations; ptest and oeqa runners.
- **Phase 3:** network boot, `fastboot` and `uuu`, LTP and kselftest, A/B update testing.

## Report layer: test records, history and reports

Results are append-only files indexed by a database; the files are the source of truth. The report, modelled on Allure's ideas, turns those records into something a person can triage in a minute: what failed, whether it's the code or the lab, whether it's new, and how measurements are trending.

### Test record

One JSON document per test execution, written beside its attachments.

```json
{
  "schema_version": "1",
  "test_id": "sensor-app/ble-power",
  "job_id": "j_01J9...",
  "attempt": 1,
  "run_id": "r_01J9...",
  "variant": "hw",
  "provider": "lab",
  "seed": null,
  "dut_id": "ficr:5a1c9e0f3b7d2c41",
  "station_id": "oakland-bench/nrf52-a",
  "target": "nrf52840dk/nrf52840@B",
  "artifact": "sha256:3f1c...",
  "status": "passed",
  "marginal": true,
  "flaky": false,
  "started_at": "2026-12-01T12:00:03Z",
  "duration_ms": 41250,
  "phases": [
    {
      "name": "idle_power",
      "result": "continue",
      "measurements": [
        { "name": "idle_current", "value": 1.28e-5, "unit": "A", "display_unit": "uA",
          "validators": [{ "op": "<=", "value": 1.5e-5 }],
          "marginal": [{ "op": "<=", "value": 1.2e-5 }],
          "outcome": "pass", "limit_source": "plan" }
      ],
      "attachments": ["attachments/idle_power/ppk2.csv"]
    }
  ],
  "diagnoses": [],
  "labels": { "owner": "firmware-team", "severity": "critical" },
  "environment": { "toolchain": "zephyr-sdk@0.17.4", "host": "bench-pi-1" }
}
```

### Results tree

Every runner reports in its own hierarchy, so a test record holds a generic **case tree**: groups of any depth, with cases as leaves. Phases stay separate. Phases are execution steps (provision, boot, run, teardown) that carry station measurements and diagnoses; cases are the outcomes a runner reports during its run phase.

| Runner | Groups → case |
| --- | --- |
| Jigworks test kit | subtest → phase |
| Twister | suite → test case |
| pytest | file → class → function (with parameters) |
| Yocto ptest | package → test |
| Yocto oeqa | module → class → method |
| LTP, kselftest | suite → test |
| JUnit XML (generic) | testsuite → testcase |

- A case has a status, duration, message, attachments and optional measurements.
- **Identity is a path.** A case's path is runner + test id + case path, e.g. `ptest:glib-2.0/gdbus-connection`. The **history key** is that path plus variant and target, so `smoke:emu` and `smoke:hw` never share a history. History, flaky detection and categories therefore work at leaf precision for every runner, and simulated and hardware results are never mixed. Tests with impairments add a hash of the applied conditions to the key, so flaky detection compares like with like.
- **Selection and gates accept any path prefix:** `unit`, `unit:kernel.semaphore`, `ptest:openssl`.
- **The report collapses to the top level** with counts at every level, and expands on demand.
- **Volume is bounded.** The index stores every non-passing case plus per-group counts; passing leaves stay in the record file and feed history in bulk, so runs with thousands of cases (common with ptest) don't bloat the database.

### On-disk layout

```
results/
  runs/<run-id>/
    run.json                 # trigger, commit, plan hash, status, gates
    provenance.json          # west.lock, SDK, tool versions
    jobs/<job-id>/
      repro.sh
      attempts/<n>/
        record.json          # the test (or build) record for this attempt
        attachments/         # console logs, captures, dumps
artifacts/sha256/<ab>/<hash>
stations/<station-id>/history.jsonl
categories.yaml              # failure categories (see below)
```

### Index

| Table | Key columns |
| --- | --- |
| `run` | id, project, commit, ref, event, plan\_hash, outcome, override, started\_at |
| `job` | id, run\_id, kind (build/test), test\_id, variant, target, station\_id, artifact, status, flaky, attempts |
| `attempt` | job\_id, n, station\_id, dut\_id, status, started\_at, duration\_ms |
| `measurement` | job\_id, attempt, phase, name, value (SI), unit, outcome, marginal |
| `diagnosis` | job\_id, phase, code, kind, message |
| `artifact` | hash, build\_id, target, commit, rom\_bytes, ram\_bytes |
| `station_event` | station\_id, at, kind, job\_id, detail |
| `lease` | id, job\_id, owner, expires\_at, heartbeat\_at, state |
| `lease_station` | lease\_id, station\_id, role |
| case | job\_id, path, status, duration\_ms, message (non-passing cases only) |
| case\_group | job\_id, path, passed, failed, broken, skipped |

**Storage.** SQLite is the store for a single coordinator, including the POC, in WAL mode with the coordinator (or a daemon-less `jigworks run`) as the only writer. All access goes through one data-access layer (an ORM or equivalent) so the backend can change without touching the rest of Jigworks. Multi-coordinator deployments (Phase 3) use **PostgreSQL** behind the same layer (SQLAlchemy). The data is relational, with joins for history and gates, and multiple coordinators need concurrent writers. Self-hosters already run Postgres, and it keeps operations ordinary. Distributed SQLite options (LiteFS, rqlite, libSQL) were considered but either keep a single writer or add operational novelty. Two rules keep the switch cheap:

- Records and attachments stay in files or object storage; the database is only an index that can be rebuilt from them.
- From Phase 2a, Jigworks's own test suite runs against both SQLite and PostgreSQL, so backend-specific SQL is caught when it's written.

### Categories

Categories group failures so a reader sees "12 failures: 9 × BLE pairing timeout, 3 × flash failed on nrf52-c" instead of 12 rows. They are declared rules, matched in order:

```yaml
categories:
  - name: "Station: flash failures"
    status: [broken]
    diagnosis: "flash_*"
  - name: BLE pairing timeouts
    status: [failed]
    message: "(?i)timeout.*pair"
```

### History, flaky and known issues

- **History:** every test id carries its last N outcomes and measurement values per target, shown as a strip and a trend line.
- **New vs. persistent:** a failure is marked new if the same history key passed in the baseline run (see Gate evaluation). If the baseline has no result for that key, or its result was `broken`, the failure is marked `new (no baseline)`.
- **Flaky:** both `passed` and `failed` on the same artifact and history key, across `retries` or within the last N runs. `broken` attempts don't count. Shown with its rate; flagged as a station problem instead if failures cluster on one station.
- **Known issues:** a failure linked to a bug (`jigworks triage link <job> <url> [--until DATE]`) is shown but excluded from gates until the optional `--until` date passes or the test passes.

### Report contents

- **POC:** static HTML. Run list; run page (status counts, gates, categories, size deltas); test page (phases, measurements against limits, diagnoses, attachments, history strip); station page (health, events); ROM/RAM trend per target.
- **Full:** a live dashboard adding a queue view, a lab map, a flaky-test board, measurement trends with annotations, owner and severity filters, and a timeline of station usage. Static export remains for air-gapped use and archives.

## Triggers and adapters

Jigworks runs standalone: it watches git, runs plans and publishes results itself. Adapters are thin outward connections, not integrations with other CI systems.

### Triggers

| Trigger | Mechanism | Phase |
| --- | --- | --- |
| Manual | `jigworks run` (local, no daemon) or `jigworks enqueue` | POC |
| Poller | `git ls-remote` on configured remotes every N seconds; no open ports. Only refs matching the plan's `branches` and `tags` are polled. PR refs are never polled in the POC, because PR code is untrusted | POC |
| Git hook | `post-receive` on a bare repo calls `jigworks enqueue` | POC |
| Schedule | Cron expressions from any scheduled event (e.g. `events.nightly`) | Phase 2a |
| Webhook | HTTP endpoint for push and PR events from GitHub, GitLab, Forgejo, Gitea | Phase 2a |
| API | `POST /runs` | Phase 2a |

### Adapters

| Adapter | Publishes | Phase |
| --- | --- | --- |
| git notes | Run summary on `refs/notes/jigworks`, so status travels with the repo | POC (optional) |
| Commit status | One status per gate plus a summary, for GitHub, GitLab, Forgejo. `incomplete` runs publish as pending (see Gate evaluation) | Phase 2a |
| PR comment | One comment edited in place: status counts, categories, size deltas, links | Phase 2a |
| Chat | Failures on main and station quarantines to Slack, Matrix or Zulip | Phase 2a |
| Submit | `jigworks submit` lets an existing CI job hand HIL work to Jigworks and wait | Phase 3 |

Integrating more deeply with existing CI systems, or with Jumpstarter, OpenHTF or Allure, is a roadmap decision, not part of this design.

## Security and trust model

The POC assumes a trusted lab on a trusted network and says so in the README. The controls below are required before Jigworks runs code it didn't write.

### Threats specific to HIL

- **Untrusted firmware on real hardware** can brick boards (lock flash or fuses), attack the lab network over radio or Ethernet, or leak data through the console.
- **Untrusted test code** runs on a bench host with USB access.
- **Credential leakage** of signing keys, forge tokens or cloud credentials.
- **Station poisoning:** a job leaves a station in a state that makes the next result false.

### Controls

| Control | Description | Phase |
| --- | --- | --- |
| Lab network isolation | Stations and bench hosts on their own VLAN; outbound only to the coordinator | Documented from POC |
| Teardown reset | Reflash a known image or mass erase before a station returns to `ready` | POC: reset; Phase 2a: reflash |
| Trust levels and approval | Runs are `trusted` or `untrusted`; untrusted HIL needs per-commit maintainer approval | Phase 2a |
| Driver guardrails | Flash drivers refuse fuse, option-byte and debug-lock writes unless the station allows it. Twister hardware variants bypass them and are `trusted`-only | Phase 2a |
| Test sandboxing | Untrusted test code in a container with only the leased devices passed through | Phase 3 |
| Secrets scoping | Secrets bound to events and trust levels, short-lived tokens, never in untrusted jobs | Phase 3 |
| AuthN / AuthZ | OIDC login; roles viewer, developer, maintainer, lab-admin | Phase 3 |
| Audit log | Every lease, approval, quarantine and secret access recorded | Phase 3 |
| Supply chain | Toolchain images pinned by digest; signed releases; artifact provenance | Phase 3 |

Once the coordinator runs as its own service (Phase 3), it never executes project code. Only workers and station agents do, and a worker running untrusted code holds nothing beyond its own lease token. In the POC everything runs in one process, which is acceptable only under the trusted-lab assumption above.

## CLI and interfaces

The CLI is the primary interface for people and agents. Every command supports `--json` with a versioned output schema, and every daemon feature has a CLI equivalent.

| Command | Does | Phase |
| --- | --- | --- |
| `jigworks init` | Scaffold `jigworks.yaml` and a sample test from a Zephyr app | POC |
| `jigworks check` | Validate the plan; print the job graph | POC |
| `jigworks run [--variant V] [--only KIND] [--target X] [--test id] [--station S]` | Run the plan locally, now, without the daemon | POC |
| `jigworks enqueue <repo> <ref> [--event E]` | Add a run to the daemon's queue | POC |
| `jigworks daemon` | Start the queue, poller, scheduler and workers | POC |
| `jigworks status [run-id]` | Queue, running jobs, or a run summary | POC |
| `jigworks logs <job-id> [-f]` | Stream or print console and job logs | POC |
| `jigworks report [--out dir]` | Generate the static report | POC |
| `jigworks lab list \| show \| check` | Inventory, station state, driver self-check | POC |
| `jigworks lab requalify <station>` | Return a quarantined station after requalification | POC |
| `jigworks lab drain <station>` | Take a station out of scheduling | Phase 2a |
| `jigworks lab lease <selector> [--for 30m]` | Hold a station interactively; drop into a Python shell with the station handle | Phase 2a |
| `jigworks repro <job-id>` | Rebuild the job's exact conditions locally | Phase 2a |
| `jigworks override <run-id> --reason R` | Accept an `incomplete` run as passed when only station failures remain; recorded with who and why | Phase 2a |
| `jigworks triage link <job-id> <url> [--until DATE]` | Mark a failure as a known issue | Phase 2a |
| `jigworks agent` | Run the remote station agent on a bench host | Phase 2a |
| `jigworks mcp` | MCP server exposing run, status, record, lease and repro | Phase 2a |

### HTTP API (Phase 2a+)

A small REST API mirrors the CLI: `/runs`, `/jobs/{id}`, `/jobs/{id}/record`, `/jobs/{id}/attachments`, `/stations`, `/leases`. Workers and station agents use the same API with their own tokens. An OpenAPI document is generated from the code.

## POC scope

The POC proves one claim: **a push to a Zephyr repo can build, test in simulation and test on a real board, with measurements, diagnoses and a trustworthy report, using one Python package, SQLite and a git remote.** It deliberately implements a thin slice of every layer, so the model is proven end to end before any layer grows. It targets about seven weeks for one engineer with AI coding assistance.

### Slice per layer

| Layer | In the POC | Deferred |
| --- | --- | --- |
| Orchestration | Plan v1 subset, job graph, local build with provenance, content-addressed artifacts, test variants and `needs`, SQLite queue, daemon, git poller, two gates (`passed`, ROM `delta_pct`) | Schedules, webhooks, `fail_fast`, API, multi-lab |
| Station | Inventory file; local-mode station handle; drivers `uhubctl`, `west` (nrfutil/jlink runner), `esptool`, `serial`; per-station locks; single-station leases with heartbeat and teardown; canary; `ready` / `leased` / `resetting` / `suspect` / `quarantined`; `lab requalify` | Remote agent, `gpio` and `meter` drivers, multi-DUT, drain |
| Test | Test kit with phases, setup/teardown, measurements with units, range and equality validators, plan `limits`, attachments, built-in station diagnosers; Twister runner on `native_sim` | Checkpoints, subtests, monitors, marginal limits, custom diagnosers, pytest plugin |
| Report | Test record v1, SQLite index, static HTML (run, test, station pages), `passed` / `failed` / `broken` / `skipped`, run outcome including `incomplete`, history strip, flaky-on-retry, ROM/RAM trend, `repro.sh` per job | Categories file, known issues, owners and severity filters, live dashboard, `jigworks repro` |

**Topologies in the POC.** Only single-node topologies, realized by two providers, `qemu` and `lab`, plus the `native_sim` provider restricted to the Twister runner for host tests. The QEMU provider implements the same node handle (power starts and stops the process, flash loads the image, console is a PTY), which proves early that tests don't care whether a node is real. It adds a few days to week 3. Multi-node topologies, BabbleSim and network fixtures start in Phase 2b.

### Explicitly out of scope

Any dependency on Jumpstarter, OpenHTF or Allure; Linux and Yocto targets (Phase 2b); Kubernetes; auth and multi-tenancy; untrusted PRs; forge adapters beyond an optional git-notes writer; release, signing and OTA.

### Reference setup

| Item | Choice | Why |
| --- | --- | --- |
| Bench host | One Linux box (NUC or Raspberry Pi 5) running Jigworks | Smallest real lab |
| Stations | 2× nRF52840 DK (on-board J-Link OB via `west flash` with the nrfutil/jlink runner), 1× ESP32-S3 DevKitC (esptool) | Two architectures, two flash paths, a sibling for failover. The nRF path needs SEGGER's J-Link software (proprietary, free to download); the bench guide covers installing it |
| Power | A USB hub on uhubctl's compatible list (named in the bench guide), driven by `uhubctl` | Power-cycle without relays. Most hubs don't really switch per-port power, so the guide names a tested model |
| Sample project | Zephyr app with ztest unit tests and two HIL tests: boot banner plus a GPIO loopback, and a timing measurement with a limit | Exercises every POC path |
| Remote | A GitHub or Forgejo repo, polled | No webhooks or open ports |

### Package layout

```
jigworks/
  plan/        # models, loader, schema export, job graph
  sched/       # queue, matcher, leases, priorities
  station/     # Station handle, inventory, states, canary
    drivers/   # uhubctl, west, pyocd, esptool, serial (+ fake for tests)
  testkit/     # test, phase, measures, validators, units, diagnosers, attach
  runners/     # jigworks (testkit), twister, command
  build/       # west runner, provenance, artifacts, size measurements
  records/     # test record model, writer, SQLite index, gates
  report/      # static HTML generator
  triggers/    # poller, enqueue
  cli/
examples/zephyr-hil-demo/
tests/         # jigworks's own tests on the fake drivers
```

Python 3.11+, Typer, Pydantic, ruamel.yaml, SQLite, Jinja2, pyserial, pyOCD, esptool. Apache-2.0.

### Milestones

| Week | Milestone | Demo |
| --- | --- | --- |
| 1 | Plan model, `check`, local build with provenance; test record model | `jigworks check` prints the job graph; artifacts hashed |
| 2 | Station handle and drivers (power, flash, console), inventory, `lab check` | Flash and read the banner on every station from the CLI |
| 3 | Test kit: phases, teardown, measurements, validators, attachments; `jigworks run` end to end | One command builds, flashes, measures and writes a test record |
| 4 | Queue, leases with heartbeat and teardown, daemon, poller | A push triggers a run with no human involved |
| 5 | Canary, station states, `lab requalify`, built-in diagnosers, `broken` vs `failed`, retry on a sibling | Unplug a board mid-run: the job is `broken`, retried elsewhere, the station is `suspect` |
| 6 | Index, gates, run outcome, static report with history and ROM trend | A push that grows ROM 2% fails the gate; the report shows why |
| 7 | Hardening, docs, sample project, demo video | A stranger installs it from the README in under an hour |

### Success criteria

1. From `pip install` to a passing HIL run on the user's own board in under 60 minutes, following the README.
2. Over 100 consecutive runs on the reference lab, no lab-caused failure is reported as `failed` (audited by hand).
3. Unplugging a leased board always produces `broken` with a station diagnosis, re-queues the job, and leaves the station `suspect` or `quarantined` with its port powered off.
4. `jigworks run` locally and the daemon produce equivalent test records for the same commit and station.
5. Plan, test record and inventory formats are documented and versioned well enough for a second project to adopt them without reading the code.

## Roadmap

Jigworks grows one thin slice at a time. Each phase starts only when the previous gate is met by real use, and every gate includes a recorded review of what to borrow next from the inspirations.

&#91;embedded content: roadmap · 4 phases, 3 gates\]

| Phase | Exit gate | Effort (approx.) |
| --- | --- | --- |
| 1 · POC | All five POC success criteria pass on the reference bench | \~7 person-weeks |
| 2a · Team-ready | Phase 2a's criteria pass on the reference bench: a clean-environment install rehearsal and a 100-run soak across bench agents stand in for outside teams ([decision 0005](decisions/0005-phase2a-gate-without-outside-teams.md)) | \~4 person-months |
| 2b · ESP-IDF, Linux and simulation | One ESP-IDF project, one Yocto project and one multi-node BLE or IP test suite run in CI on QEMU/bsim and real boards ([plan](phase2b_plan.md)) | \~4–5 person-months |
| 3 · Multi-lab service | Two or more labs on one coordinator; untrusted PRs gated in production | \~6–9 person-months |
| 4 · Ecosystem | Ongoing; driven by contributors and adopters | Ongoing |

**Phase 2a** is everything outside teams need to adopt Jigworks on their own Zephyr labs: the remote station agent, `gpio` and `meter` drivers (so power and timing gates work on hardware), `repro`, `drain` and interactive leases, the pytest runner, webhooks, schedules and the API, forge and chat adapters, trust levels and approval, driver guardrails, and the MCP server. **Phase 2b** broadens what can be tested: ESP-IDF projects first (decision 0007), then Yocto through kas, storage and shell drivers, the test kit on `native_sim`, BabbleSim, multi-node topologies and simulated network fixtures. 2b may start in parallel once 2a's remote agent is stable, but the 2a gate doesn't wait on it. **Phase 3** adds, besides multi-lab coordination: the PostgreSQL backend, auth and roles, test sandboxing, IP mixed topologies, Renode and physical network fixtures.

### Public labs

The project doesn't plan to operate a hosted public lab. Phase 3's multi-lab coordinator, trust levels and untrusted-PR approval are built so silicon vendors and board makers can run public labs for their own boards. They have the hardware, the motivation (conformance across boards and releases) and the budget. The Phase 3 gate review applies one rule: the project operates a shared lab only if a sponsor commits hardware and an operator for at least a year. Otherwise it stays a documented recipe.

### Inspiration review at each gate

Each gate ends with a short written review, kept in the repo under `docs/decisions/`. It answers the same questions for each of Jumpstarter, OpenHTF and Allure:

1. **Borrow:** which of its features did users ask for, or would have avoided a real failure we saw? Those become candidate features for the next phase, designed in Jigworks's model.
2. **Diverge:** where has Jigworks's model deliberately differed, and is the reason still valid?
3. **Interoperate or replace:** has a Jigworks component grown to the point where reading or writing the other project's format, or using the project itself for that layer, would be less work and serve users better? Only a yes with evidence (maintenance cost, user requests, feature gap) moves this from a question to a roadmap item.

The expected candidates to watch, based on today's understanding:

| Project | Likely to borrow next | Possible later interop question |
| --- | --- | --- |
| Jumpstarter | Driver catalog breadth; network exporter design; lease selectors over many labs | Could its exporters serve as Jigworks stations? |
| OpenHTF | Monitors, multi-dimensional measurements, diagnoser patterns, subtests | Could OpenHTF test records be imported, so production-test history sits beside CI history? |
| Allure | Categories UX, history and retry views, timeline, environment widget | Could test records be exported for teams that already use Allure? |

## Open-source project, risks and open questions

### Project setup

- **License:** Apache-2.0, including the plan, test record and inventory schemas, which anyone may implement.
- **Repos:** one repo (`jigworks`) holding core, drivers, test kit and report until a part needs its own release cadence. `jigworks-examples` for sample projects and the reference bench guide.
- **Credit the inspirations:** a docs page maps each Jigworks concept to its Jumpstarter, OpenHTF or Allure counterpart, with links. This helps users and keeps the project honest about where ideas came from.
- **Contribution surfaces, by expected volume:** drivers, diagnosers, runners, report views, core.
- **Docs first:** "build a two-station lab for under $150" is the best adoption lever; the spec docs come second.
- **Dogfooding:** Jigworks tests itself with fake drivers in software and the reference bench for HIL.
- **Governance:** maintainer-led, with a written path to a small steering group once three or more organizations contribute.

### Risks

| Risk | Likelihood | Impact | Mitigation |
| --- | --- | --- | --- |
| Rebuilding what Jumpstarter, OpenHTF or Allure already do well | High | Medium | Thin slices; reuse CLI tools in drivers; gate reviews decide adoption with evidence |
| Lab flakiness makes Jigworks look flaky | High | High | Diagnoses and `broken` status are POC scope; reference hardware list |
| Driver maintenance burden across probes and vendors | Medium | High | Wrap standard tools; keep drivers tiny; accept community drivers with tests on fake hardware |
| Test kit overlaps with pytest habits | Medium | Medium | pytest runner in Phase 2a; the kit stays small and Pythonic |
| Reference bench depends on proprietary J-Link software | Medium | Low | Document installing it; keep `pyocd` and `openocd` drivers for CMSIS-DAP boards |
| Scope creep into a general CI engine | High | High | Non-goals; adapters stay thin |
| Format churn breaks adopters | Medium | High | `schema_version`, migrations, compatibility tests |
| Solo-maintainer bus factor | High | Medium | Small core, clear docs, early co-maintainers from adopting teams |

### Open questions

None right now. Questions are added here as they come up and removed once decided; decisions live in the section they affect.

## Appendix: Inspirations and stance

Jigworks borrows concepts and terms, not code or formats, from many open-source projects. No single project is the model for a layer: each layer draws on several sources, and every borrowed idea is cited to where it came from. Three projects are the primary references whose vocabulary Jigworks adopts most directly; the catalog that follows cites the rest, by layer.

### Stance on dependencies

- **No runtime dependency** on Jumpstarter, OpenHTF or Allure, in the POC or in the vision described here.
- **Same words, same meanings.** Where Jigworks uses one of their terms, it means what they mean, so people who know those projects feel at home. Where the meaning differs, Jigworks uses a different word.
- **Own formats, kept simple.** Jigworks defines its own plan, test record and report data. They are designed to be easy to map to the others later, but compatibility is not a design constraint today.
- **Revisit deliberately.** At each roadmap gate, the project reviews whether any inspiration has a feature worth adopting, and whether interoperability or replacement of a Jigworks component has become the better trade. Those decisions are recorded, not assumed.

### Primary references

| Layer | Inspired by | What we take | What we leave |
| --- | --- | --- | --- |
| Station | [Jumpstarter](https://jumpstarter.dev) | A host-side agent that exposes boards over the network; drivers per capability (power, flash, console, I/O); leases with labels and selectors; the same API for humans, scripts, CI and agents | Kubernetes CRDs and operator, gRPC protocol, controller/router split, its driver catalog |
| Test | [OpenHTF](https://www.openhtf.com/concepts) | DUT and station identity; phases with setup and teardown; checkpoints and subtests; measurements with units, validators and marginal limits; monitors; diagnoses; attachments; one test record per run | Operator UI and prompts, plug lifecycle, its configuration system, its record format |
| Report | [Allure](https://allurereport.org) | Steps and attachments in reports; failure categories defined by rules; history and trends across runs; retries and flaky status shown honestly; environment and executor info; owners and severity labels | Its results file format, Java report generator, TestOps server |
| Orchestration | (none of the three) | Plans, runs, jobs, variants, triggers, gates, provenance: Jigworks's own | n/a |

### Inspiration catalog

Open-source projects only for now. Each row names the idea Jigworks takes, not a dependency. The catalog is a living list: new sources are added with the idea they contribute, and the gate reviews in the roadmap draw on it.

#### Station and lab

| Project | Idea taken |
| --- | --- |
| [Jumpstarter](https://jumpstarter.dev) | Host-side exporter, drivers per capability, leases with selectors, one API for people, CI and agents |
| [Labgrid](https://labgrid.readthedocs.io) | Device strategies as a state machine (off, bootloader, shell); known states before a test |
| [LAVA](https://www.lavasoftware.org) | Multi-node jobs across several devices; health checks; long-run lab operations |
| [tbot](https://tbot.tools) | Python board automation with context-managed setup and teardown |
| [boardfarm](https://github.com/lgirdk/boardfarm) | Test framework for networked devices with device and environment templates |
| [teleprobe](https://github.com/embassy-rs/teleprobe) | Remote probe server that powers Embassy's HIL rig; run a test on a remote MCU as if local |
| [probe-rs](https://probe.rs) | Flashing and debugging library; remote server mode; `embedded-test` runner on target |
| [pyOCD](https://pyocd.io), [OpenOCD](https://openocd.org), [esptool](https://github.com/espressif/esptool) | The flash and debug tools embedded drivers wrap |
| [sigrok](https://sigrok.org) | One abstraction over many logic analyzers, meters and supplies; a model for instrument drivers |
| [PyVISA](https://pyvisa.readthedocs.io) | SCPI instrument control behind a common API |
| [uhubctl](https://github.com/mvp/uhubctl) | Per-port USB power switching as the cheapest power driver |
| SDWire and similar SD muxes | Let a host rewrite a board's boot media between runs; the cheapest Linux provisioning path |

#### Simulation

| Project | Idea taken |
| --- | --- |
| [QEMU](https://www.qemu.org) | The baseline provider; record/replay and instruction counting for determinism; QMP and qtest for control |
| [Renode](https://renode.io) | Whole-board simulation of real images; multi-node machines on shared wireless and Ethernet media |
| [Zephyr native\_sim and emulators](https://docs.zephyrproject.org/latest/boards/native/native_sim/doc/index.html) | Firmware as a host process; emulated I2C/SPI peripherals for driver tests |
| [BabbleSim](https://babblesim.github.io) | Deterministic 2.4 GHz and 802.15.4 PHY simulation on simulated time; seeded replay |
| [Bumble](https://github.com/google/bumble) | Python Bluetooth host and virtual controller; a scriptable BLE peer for real or simulated devices; error injection a normal stack can't do |
| [Root Canal](https://android.googlesource.com/platform/packages/modules/Bluetooth/+/main/tools/rootcanal/) | Virtual Bluetooth controller used by the Android emulator |
| [netsim](https://android.googlesource.com/platform/tools/netsim/) | Multi-device, multi-radio simulation (BLE, Classic, Wi-Fi, UWB) with radio-level control and packet capture |
| [OpenThread simulation and OTNS](https://github.com/openthread/ot-ns) | Simulated Thread nodes; mesh topologies with scriptable placement and radio models |
| [mac80211\_hwsim](https://docs.kernel.org/networking/mac80211_hwsim/mac80211_hwsim.html) + [wmediumd](https://github.com/bcopeland/wmediumd) | Simulated Wi-Fi radios that behave like real hardware to hostapd and wpa\_supplicant; per-link loss and SNR |
| [cocotb](https://www.cocotb.org) | One Python test API over many interchangeable simulators: the shape of Jigworks' provider interface |
| [Avatar²](https://github.com/avatartwo/avatar2) | Orchestrating hybrid setups that mix emulation and real hardware |
| [HALucinator](https://github.com/ucsb-seclab/hal-fuzz), [Fuzzware](https://github.com/fuzzware-fuzzer/fuzzware) | Rehosting firmware without full peripheral models |
| [Unicorn](https://www.unicorn-engine.org), [Qiling](https://github.com/qilingframework/qiling) | Lightweight CPU emulation for unit-level firmware execution |
| [FMI / FMPy](https://fmi-standard.org), [SystemC](https://systemc.org) | Co-simulation standards: time synchronization across simulators sharing a medium |
| [Gazebo](https://gazebosim.org), [Webots](https://cyberbotics.com) | Simulating the physical world around a device (sensors, motion) for robotics firmware |

#### Networks

| Project | Idea taken |
| --- | --- |
| [Containerlab](https://containerlab.dev) | Topology as code with one-command deploy and destroy |
| [Mininet](https://mininet.org), [Mininet-WiFi](https://mininet-wifi.github.io) | Emulated networks with per-link bandwidth, delay and loss; Wi-Fi via hwsim |
| [netem](https://man7.org/linux/man-pages/man8/tc-netem.8.html) | The Linux impairment primitive behind most tools |
| [Toxiproxy](https://github.com/Shopify/toxiproxy) | Changing network faults mid-test through an API |
| [Testcontainers](https://testcontainers.com) | Ephemeral services with health checks and guaranteed cleanup |
| [ns-3](https://www.nsnam.org) | Detailed wireless and cellular models, bridgeable to real or emulated nodes |
| [GNS3](https://www.gns3.com) | Mixed virtual and physical network labs |
| [Pumba](https://github.com/alexei-led/pumba) | Scheduled network chaos against containers |
| [Zephyr net-tools](https://github.com/zephyrproject-rtos/net-tools) | TAP, SLIP and bridge setup for QEMU and native\_sim networking |
| [ot-br-posix](https://github.com/openthread/ot-br-posix) | Open Thread border router as a network instrument |
| [srsRAN](https://www.srsran.com), [Open5GS](https://open5gs.org) | Private LTE and 5G networks for cellular device tests |
| [Wireshark / tshark](https://www.wireshark.org) | Packet captures as first-class test attachments |

#### Test structure and multi-device tests

| Project | Idea taken |
| --- | --- |
| [OpenHTF](https://www.openhtf.com) | Phases, measurements, validators, diagnoses, test records |
| [Mobly](https://github.com/google/mobly) | Multi-device test framework with controllers for devices and lab gear (attenuators, sniffers) |
| [Pandora / Avatar](https://github.com/google/avatar) + [bt-test-interfaces](https://github.com/google/bt-test-interfaces) | Interoperability tests across Bluetooth stacks through a common gRPC test interface, with Bumble as the reference peer |
| [pytest](https://pytest.org) | Fixtures with scopes; plugins; parametrization |
| [pytest-embedded](https://github.com/espressif/pytest-embedded) | Pluggable services (serial, QEMU, hardware) behind one test API; multi-DUT |
| [Twister and ztest](https://docs.zephyrproject.org/latest/develop/test/twister.html) | Zephyr's test runner, harness types and hardware maps |
| [embedded-test](https://github.com/probe-rs/embedded-test) | On-target test harness with host-side runner |
| [Robot Framework](https://robotframework.org) | Keyword-driven tests; used by Renode |
| [Hypothesis](https://hypothesis.works) | Property-based tests and shrinking failures to minimal cases |
| Yocto oeqa and ptest | Image-level runtime tests and per-package upstream suites; the standard Yocto test entry points |
| LTP, kselftest | Kernel and userspace conformance suites with a suite → test structure |

#### Reporting and results

| Project | Idea taken |
| --- | --- |
| [Allure](https://allurereport.org) | Steps, attachments, categories, history, retries, environment |
| [ReportPortal](https://reportportal.io) | Failure triage across launches; automatic analysis of recurring failures |
| [SQUAD](https://github.com/Linaro/squad) | Results and metrics across builds and environments for Linaro's kernel testing |
| [KCIDB](https://github.com/kernelci/kcidb) | A common results schema that many CI systems submit to |

#### Orchestration and reproducibility

| Project | Idea taken |
| --- | --- |
| [KernelCI](https://kernelci.org) | Distributed labs, result aggregation, automated regression bisection |
| [Zuul](https://zuul-ci.org) | Gating with speculative merges across repos |
| [Dagger](https://dagger.io) | Local-first pipelines that run the same on a laptop and in CI |
| [Buildbot](https://buildbot.net), [Woodpecker](https://woodpecker-ci.org) | Small, self-hosted CI cores worth reading |
| [Nix](https://nixos.org), [Bazel](https://bazel.build) | Hermetic toolchains and content-addressed caching |
| [Pigweed](https://pigweed.dev) | Presubmit design and target runners for embedded projects |
| kas | Reproducible Yocto builds from one locked config file |
