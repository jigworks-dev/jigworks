# Jigworks: Implementation Plan

Companion to [jigworks_specification.md](jigworks_specification.md). This plan covers **Phase 1 (POC)** in detail, then sketches Phases 2a, 2b and 3 at the level needed to avoid painting the POC into a corner.

The POC claim being proven: *a push to a Zephyr repo can build, test in simulation and test on a real board, with measurements, diagnoses and a trustworthy report, using one Python package, SQLite and a git remote.*

---

## 1. Guiding implementation rules

These turn the spec's principles into coding rules that every milestone follows.

1. **One execution path.** `jigworks run` (no daemon) and the daemon both drive the same `Engine` object. The only difference is who enqueues and who streams output. This is what makes success criterion 4 (equivalent records) true by construction rather than by testing.
2. **Files are the source of truth; SQLite is a rebuildable index.** Every write goes file-first (`record.json`), then index. A `jigworks index rebuild` (internal/dev command) must reproduce the index from `results/` at all times; a test enforces it.
3. **Core has no vendor imports.** `plan/`, `sched/`, `testkit/`, `records/` must not import `serial`, `pyocd`, `esptool`, or shell out. An import-linter rule (or a simple test that walks imports) enforces it.
4. **Everything on fakes first.** Every driver has a fake; every hardware behaviour in the success criteria (unplug mid-run, flash failure, silent console) has a fake-driver scenario test before it is tried on the bench.
5. **Pydantic models are the schema.** Plan, inventory, test record, run record and CLI `--json` outputs are Pydantic v2 models. JSON Schemas are generated into `schemas/` and a test fails if the committed schemas are stale.
6. **Parent owns the lease, child runs the test.** Each test job attempt runs its phases in a subprocess. The parent process holds the lease, the station lock and the heartbeat, enforces the timeout, and always runs station teardown after the child exits or is killed. This is the simplest way to make "every lease ends in teardown" hold even when test code hangs or crashes.

---

## 2. Decisions the spec leaves open (proposed defaults)

The spec is complete at the model level but leaves some mechanics unstated. Proposed defaults below; each is cheap to change before the milestone that needs it.

| # | Question | Proposed default | Needed by |
| --- | --- | --- | --- |
| D1 | Where do results, artifacts, index, locks and daemon config live? | A **Jigworks home** directory: `$JIGWORKS_HOME`, default `~/.local/share/jigworks/`, holding `results/`, `artifacts/`, `index.db`, `locks/`, `work/`, `config.yaml`. `--home` overrides per command. | Week 1 |
| D2 | How is inventory found? | `--inventory PATH`, else `config.yaml: inventory:`, else `./lab/`. `jigworks check` without inventory validates everything except `lab` variant expansion and says so. | Week 1–2 |
| D3 | Daemon config (remotes to poll, interval, worker slots) has no spec format | `config.yaml` in the home dir: `inventory`, `repos: [{url, name, poll_interval}]`, `workers: {host: N, emulated: N}`, `health: {...}` thresholds. Versioned like the plan. | Week 4 |
| D4 | CLI ↔ daemon IPC (`enqueue`, `status`, `logs -f`, `run` while a daemon is up) | **HTTP over a Unix domain socket** in the home dir (stdlib `http.server` + `socketserver.UnixStreamServer`, or a tiny ASGI app). It becomes the Phase 2a REST API by adding a TCP listener and auth. | Week 4 |
| D5 | Flashing and QEMU need more than the content-addressed `.hex`/`.elf` (`west flash` reads `runners.yaml`; QEMU needs machine flags) | Keep the build directory in `work/builds/<artifact-hash>/` for the POC (LRU-pruned), and flash with `west flash -d <dir> --hex-file <store path>` so the bytes flashed are the hashed bytes. At build time also save `zephyr/runners.yaml` and the resolved QEMU command line as artifact metadata, so Phase 2a `repro` can work from the store alone. | Week 2–3 |
| D6 | Plan v1 **subset** for the POC | In: `schema_version`, `name`, `defaults` (`toolchain`, `manifest`, `timeout`, `env`), `builds[]` (all v1 fields), `tests[]` (all v1 fields except `topology`), `limits`, `gates[]`, `events` (`push`, `tag`, `manual`; `pr` and cron events parsed and validated but not triggered). `include` supports local paths only. `fail_fast` parsed, warns "not implemented". `topologies` rejected with a clear "Phase 2b" error. | Week 1 |
| D7 | IDs | ULIDs with type prefix: `r_`, `j_`, `l_` (lease). Sortable, collision-free without coordination. | Week 1 |
| D8 | ROM/RAM measurement source | Parse the linker "Memory region / Used Size" table Zephyr prints (or `zephyr/zephyr.stat` if present); fall back to `pyelftools` section sums (ROM = alloc non-write + initialized data load; RAM = write-alloc incl. bss). Stored in bytes. | Week 1 |
| D9 | Health and canary defaults | Canary if idle > 30 min; health = EWMA(α=0.3) of station-diagnosis rate; quarantine when two consecutive canaries fail or health > 0.5 over ≥ 4 jobs; retry budget 2 for `broken`; `requalify` = 3 × (power-cycle, flash canary, expect banner). All in `config.yaml`. | Week 5 |
| D10 | Units library | Own small `testkit/units.py` (SI base + prefixes for A, V, W, s, Hz, B, plus dimensionless/%), not `pint`. Keeps the surface small and parsing exact (`15uA`, `2s`, `10kHz`, `2%`). | Week 3 |
| D11 | Tooling | `uv` for env/lock, `ruff` (lint+format), `pyright` (basic), `pytest`, `pytest-timeout`; GitHub Actions for Jigworks's own unit tests; QEMU e2e job gated on a Zephyr SDK container. | Week 0 |

---

## 3. Repository layout

Follows the spec's package layout, with two additions (`engine` concerns live in `sched/`; `util/` for shared parsing).

```
pyproject.toml            # hatchling build, uv lock, entry point `jigworks = jigworks.cli:app`
src/jigworks/
  __init__.py             # public test-kit API re-exports: test, phase, measures, Measurement, units, ...
  util/                   # ids (ULID), durations ("10m"), quantities, yaml loader, clock, fs (atomic write)
  plan/
    models.py             # Plan, Build, Test, Variant, Limit, Gate, Event (Pydantic)
    loader.py             # ruamel safe 1.2 loader + lint (anchors, ambiguous scalars), include
    selectors.py          # Selector parse/match, revision comparison
    compile.py            # event selection -> JobGraph (versioned JSON)
    check.py              # all `jigworks check` rules, returns diagnostics with locations
    schema.py             # JSON Schema export
  station/
    inventory.py          # Inventory/Station/Device/Instrument models + loader
    handle.py             # Station / Node handle given to tests (t.dut, t.node(role))
    states.py             # state machine + transitions (pure)
    canary.py
    lock.py               # per-station flock
    drivers/
      base.py             # Power, Flash, Console, (Gpio, Meter stubs) protocols
      uhubctl.py  west.py  esptool.py  pyocd.py  serial.py  none.py
      fake.py             # scriptable fakes incl. fault injection
    providers/
      lab.py  qemu.py  native_sim.py
  sched/
    queue.py              # SQLite queue, priorities, aging
    matcher.py            # selector -> station choice, unschedulable detection
    leases.py             # lease grant/heartbeat/revoke/expire
    engine.py             # Run lifecycle: resolve, compile, build, run, diagnose/retry, gate, report
    executor.py           # per-attempt subprocess, timeout, station teardown
    daemon.py             # scheduler loop, worker pool, poller thread, UDS API
  build/
    west.py  command.py   # build runners
    provenance.py         # west manifest --freeze, SDK/cmake/ninja/dtc versions, toolchain check
    artifacts.py          # content-addressed store
    size.py               # ROM/RAM extraction
  testkit/
    api.py                # test(), phase(), measures(), checkpoint() (POC: error "Phase 2a")
    units.py  validators.py  measurement.py
    runner.py             # phase execution engine (results, repeat, teardown rules)
    diagnosers.py         # built-in station diagnosers + @diagnoses hook
    context.py            # `t`: dut, node(), artifact, measure, attach, clock, meter
  runners/
    jigworks.py  twister.py  command.py
  records/
    models.py             # TestRecord, BuildRecord, RunRecord, Case tree
    writer.py             # results/ layout, atomic writes, repro.sh
    index.py              # SQLAlchemy Core tables + upserts + rebuild
    history.py            # history keys, flaky, new-vs-persistent
    gates.py              # expression grammar + evaluation + run outcome
  report/
    generate.py  templates/  static/   # Jinja2, inline SVG charts, no JS build
  triggers/
    poller.py  enqueue.py  githook.py
  adapters/
    gitnotes.py
  cli/
    __init__.py  run.py  check.py  lab.py  daemon.py  report.py  ...  output.py (--json envelopes)
schemas/                  # generated JSON Schemas (plan, inventory, record, run, cli outputs)
examples/zephyr-hil-demo/ # sample app, jigworks.yaml, lab/, tests/hil/*.py
tests/
  unit/  integration/  e2e_qemu/  bench/   # bench = manual/hardware acceptance scripts
docs/
  quickstart.md  plan-format.md  inventory-format.md  record-format.md
  concept-mapping.md  bench-guide.md  security.md  decisions/
```

Dependencies: `typer`, `pydantic>=2`, `ruamel.yaml`, `sqlalchemy>=2` (Core, SQLite now / Postgres later), `jinja2`, `pyserial`, `pyocd`, `esptool`, `python-ulid`, `pyelftools`. Dev: `pytest`, `pytest-timeout`, `ruff`, `pyright`, `hypothesis` (for selector/units/grammar parsing).

---

## 4. POC milestones

Seven weeks, matching the spec's milestone table, plus a half-week of skeleton work folded into week 1. Each milestone ends with its spec demo plus automated tests that keep it working.

### Week 0–1 · Skeleton, plan model, `check`, local build, record model

**Build**

- Project skeleton: `pyproject.toml`, uv lock, ruff/pyright/pytest config, CI workflow, `jigworks --version`, `--json` output envelope (`{"schema": "jigworks.cli.<cmd>/1", "data": ...}`), home-dir resolution (D1).
- `util/`: ULIDs, duration parsing, quantity parsing (shared with units later), atomic file write.
- `plan/loader.py`: ruamel `YAML(typ="safe", pure=True)` with version 1.2; compose-level lint that rejects anchors/aliases and flags **plain** (unquoted) scalars `yes|no|on|off|y|n|true-ish variants`; local `include` merge.
- `plan/models.py`: the D6 subset with strict Pydantic models (`extra="forbid"`), locations preserved for error messages (line/col from ruamel nodes).
- `plan/selectors.py`: exact, set, presence, revision comparison (letters alphabetical, numeric/dotted numeric; mixing schemes for one board is an error).
- `plan/compile.py`: event → selected tests/variants (`test` or `test:variant`, omitted = all); variant kind from provider; one build job per (build, target); test jobs per variant (lab variants expand per matching build target via inventory, D2); edges from `build` and `needs`; emit versioned JobGraph JSON.
- `plan/check.py`: all spec'd check rules for the subset — ambiguous scalars, anchors, unknown keys, `needs` closure per event, `tests` gates referencing unselected variants, lab variant matching no build target, mixed revision schemes, plan limits on undeclared measurements or mismatched units (the latter is a stub until week 3 when tests can be imported for their declarations).
- `build/`: `west build -b <target> -d <dir> <source> -- <extra_args>` and `build.command`; toolchain check (installed SDK version vs `toolchain`, fail run on mismatch; `image@sha256:` accepted and recorded but container execution is a stretch goal); provenance (`west manifest --freeze`, SDK, cmake, ninja, dtc, python, host, flags); artifact hashing into `artifacts/sha256/<ab>/<hash>`; ROM/RAM/build_time (D8); BuildRecord with a `build` phase holding those measurements.
- `records/models.py`: TestRecord v1 (as in spec, incl. case tree), BuildRecord, RunRecord; `records/writer.py`: on-disk layout.
- `jigworks check [--event E] [--json]` prints the job graph as a tree / JSON.

**Tests**

- Golden-file tests for the spec's example plan → job graph.
- Property tests for selectors and duration/quantity parsing.
- Build tests using `build.command` with a fake script that emits a tiny ELF (checked-in fixture), so CI needs no Zephyr.
- Schema freshness test.

**Demo:** `jigworks check` on `examples/zephyr-hil-demo` prints the job graph; `jigworks run --only builds` (internal) hashes artifacts and writes build records.

### Week 2 · Station handle, drivers, inventory, `lab check`

**Build**

- `station/inventory.py`: models for `stations.yaml` (labels merge device-over-station, devices, instruments, canary); validation; `jigworks lab list | show`.
- `drivers/base.py` protocols: `Power.on/off/cycle`, `Flash.flash(artifact)/erase/reset/device_id`, `Console.open/expect/send/close`. Every call is timestamped into a driver action log owned by the handle.
- Drivers: `uhubctl` (`uhubctl -l <hub> -p <port> -a on|off|cycle`, verify via status output), `west` (D5; `--runner nrfutil|jlink --dev-id <serial>`; `device_id` reads FICR DEVICEID via nrfutil/`nrfjprog --memrd`), `esptool` (`write_flash`, `read_mac` for `dut_id`, reset via DTR/RTS), `pyocd` (flash/reset/unique ID), `serial` (pyserial reader thread → ring buffer + timestamped log file; `expect` with regex and timeout on the buffer), `none`.
- `drivers/fake.py`: scriptable fake power/flash/console: banner after flash, configurable faults (`flash_fails`, `console_silent`, `unplug_after=<s>` that makes every later call raise `DeviceGone`).
- Driver errors are typed (`DriverError` with a `code` like `flash_failed`, `console_silent`, `device_gone`) so diagnosers can map them without parsing strings.
- `station/handle.py`: `Station`/`Node` handle exposing `power`, `flash`, `console`, `dut_id`, plus `t.dut` / `t.node(role)` resolution.
- `station/lock.py`: `fcntl.flock` on `locks/<station>.lock`, non-blocking with clear "held by pid N" error.
- `jigworks lab check [station]`: per driver self-check (tool on PATH, port exists, probe present, hub port switchable), then power-cycle + flash canary + expect banner.

**Tests:** driver command construction (subprocess mocked); serial `expect` against a PTY pair (`os.openpty`), including partial lines and timeouts; fake-driver fault scenarios; lock contention.

**Demo:** on the reference bench, `jigworks lab check` flashes and reads the banner on all three stations.

### Week 3 · Test kit, QEMU provider, `jigworks run` end to end

**Build**

- `testkit/units.py` (D10), `measurement.py` (name, unit, optional dimensions; values stored SI with display unit), `validators.py` (`in_range`, `equals`, plus `matches`/`within_pct` cheaply; marginal limits are deferred per spec but the record fields exist), plan `limits` override with `limit_source: test|plan` and per target/variant overrides.
- `testkit/api.py`: `test()`, `@phase(kind=...)`, `@measures(...)`, `t.measure`, `t.attach`, `t.clock`. `checkpoint()`, `subtest()`, `@monitors` raise "not in POC" so the API names are reserved.
- `testkit/runner.py`: phase results `continue/stop/repeat(bounded)/skip/fail`; unset declared measurement fails the phase; exceptions → phase error (to diagnosers); **teardown phases run whenever all setup phases completed**, including after timeouts (child installs SIGTERM handler that jumps to teardown; parent SIGKILLs after a grace period).
- `testkit/diagnosers.py`: built-ins `flash_failed`, `boot_banner_missing`, `console_silent`, `reset_failed`, `lease_revoked`, `device_gone`, plus `sim_setup_failed` for QEMU; status derivation (`station`/`test` kind → `broken`, `code` → `failed`, none + failed validator → `failed`).
- `runners/jigworks.py`: import `entry` (`path.py:name`), build context, run, emit TestRecord + attachments (console log, driver action log auto-attached). `runners/twister.py`: `west twister -T <path> -p native_sim --outdir`, convert `twister.json` → case tree (suite → case), hash binaries. `runners/command.py`: run command with `$JIGWORKS_OUT`, parse JUnit XML and optional `measurements.json`.
- `providers/qemu.py`: implements the node handle: `flash` stores the artifact (+ recorded QEMU cmdline, D5), `power.on` spawns QEMU under a PTY in its own process group, `power.off` kills the group, `console` reads the PTY. Teardown verifies the process group is gone. `providers/native_sim.py`: Twister-only in POC. `providers/lab.py`: wraps inventory station handle.
- `sched/executor.py`: per-attempt subprocess (rule 6) with timeout, attempt directory, record write.
- `sched/engine.py` (local mode, no queue yet): resolve → compile → build → run jobs respecting `needs` (dependents `skipped` with `needs_not_met`) → write run.json. Station matching here is a simple in-process version of week 4's matcher.
- `jigworks run [--variant] [--only] [--target] [--test] [--station] [--json]` and `jigworks init` (scaffold plan + sample test from a Zephyr app dir).
- `repro.sh` per job (equivalent `jigworks run` invocation with commit, test, variant, target, station).
- Complete the week-1 `check` rule: limits vs declared measurements/units, by importing test modules.

**Tests:** phase-engine matrix (setup fails → no teardown; main fails → teardown runs; timeout → teardown runs; repeat bound); validator/limit precedence; end-to-end `jigworks run` on fakes producing a golden record; QEMU e2e (`qemu_cortex_m3` hello-world, marked `e2e_qemu`, runs in the SDK container in CI).

**Demo:** one command builds, flashes an nRF52840 DK, measures a timing value against a limit and writes a test record; the same test's `emu` variant passes on QEMU.

### Week 4 · Queue, leases, daemon, poller

**Build**

- `records/index.py`: SQLAlchemy Core schema for all spec tables (`run`, `job`, `attempt`, `measurement`, `diagnosis`, `artifact`, `station_event`, `lease`, `lease_station`, `case`, `case_group`) plus `queue`; WAL mode; single-writer assertion. (Pulled forward from week 6 because queue and leases need it.)
- `sched/queue.py`: priority classes (release 100, interactive 80, pr 50, nightly 20, background 10), FIFO with aging within class.
- `sched/matcher.py`: filter `ready` + selector, prefer best health then LRU, `unschedulable` when no inventory station could ever match.
- `sched/leases.py`: grant (row + flock), heartbeat every 15 s from the parent, revoke after 60 s silence, TTL, state `active/released/revoked`; every lease end → station teardown (stop console capture, power off or reset, release handles, record outcome, → `resetting` → `ready`/`suspect`).
- `sched/daemon.py`: scheduler loop, worker pool (threads supervising per-attempt subprocesses; slots per variant kind from D3), poller thread, UDS HTTP API (D4): `POST /runs`, `GET /runs/{id}`, `GET /jobs/{id}/logs?follow=1`, `GET /status`. Graceful shutdown that tears down every active lease.
- `triggers/poller.py`: `git ls-remote` per configured repo; only refs matching the plan's `branches`/`tags`; dedupe by (repo, ref, sha); fetch into a bare mirror in `work/repos/`, checkout into a per-run worktree. `triggers/enqueue.py` + `jigworks enqueue <repo> <ref> [--event]`; `githook.py` emits a `post-receive` script.
- `jigworks run` detects a running daemon (socket present and responsive) and submits at `interactive` priority, streaming output; otherwise runs in-process holding station locks.
- `jigworks daemon`, `jigworks status [run-id]`, `jigworks logs <job-id> [-f]`.

**Tests:** queue ordering and aging; matcher (unschedulable, health/LRU tiebreak); lease expiry with a frozen clock; daemon integration test on fakes (enqueue → run → records); crash test: kill the worker subprocess mid-phase → lease revoked, teardown ran, job `broken` with `lease_revoked`.

**Demo:** `git push` to the polled remote triggers a run with no human involved.

### Week 5 · Health: canary, station states, requalify, broken vs failed, retry on sibling

**Build**

- `station/states.py`: pure state machine for `ready/leased/resetting/suspect/quarantined` (`drained` reserved), every transition written as a `station_event` and to `stations/<id>/history.jsonl`.
- `station/canary.py`: flash `canary.image`, expect `canary.expect`; run before a lease if idle > N; on entering `suspect` enqueue a `background` canary job that bypasses `ready`-only matching.
- Health score (D9) updated per job from station-kind diagnoses; quarantine on two consecutive failed canaries or threshold; notify = log + station page (chat adapter is Phase 2a) + optional hook command in config.
- `jigworks lab requalify <station>`.
- Retry policy in `engine`: `broken` + station diagnosis → retry on a different matching station within budget; if none, wait for the same station's canary until the job timeout, else stay `broken`. `failed` retried only with `retries`; pass after fail on same artifact → `passed` + `flaky`. Job status = last attempt; every attempt keeps its record.
- Unplug handling end to end: serial `SerialException`/disappearing port and probe-not-found map to `device_gone` (station kind); teardown still powers the hub port off (uhubctl is independent of the device).

**Tests:** state-machine table tests; fake-driver unplug scenario → `broken`, retried on sibling, original `suspect`, port off; two failed canaries → `quarantined`; requalify path; flaky-on-retry.

**Demo:** unplug a board mid-run: the job is `broken`, retried on the sibling DK, and the unplugged station is `suspect` with its port powered off.

### Week 6 · Index, gates, run outcome, static report

**Build**

- Index ingestion of all records (non-passing cases + per-group counts only; passing leaves stay in files), and `index rebuild` from `results/`.
- `records/gates.py`: tiny grammar, hand-written parser, no `eval`: `passed`, and comparisons over `value`, `delta`, `delta_pct` with `<, <=, ==, >=, >` and numeric literals with optional units. POC gate types: `tests` + `passed` and `measurement` + `delta_pct`. Scope rules, `passed/failed/unknown` semantics, `no_baseline` note, baseline selection (push: last completed run on same branch; tag/manual: `baseline` field or none).
- Run outcome `passed/failed/incomplete`, written to run.json and index.
- `records/history.py`: history key (runner + test id + case path + variant + target), last-N strip, flaky-on-retry, new vs persistent vs `new (no baseline)`.
- `report/`: Jinja2 static site: run list; run page (status counts, gates with reasons, size deltas); test page (phases, measurements vs limits with limit source, diagnoses, attachments, history strip, repro command); station page (state, health, events); ROM/RAM trend per target as inline SVG. `jigworks report [--out dir]`; daemon regenerates after each run.
- `adapters/gitnotes.py` (optional): run summary on `refs/notes/jigworks`.

**Tests:** gate grammar property tests; gate semantics table (broken → unknown, no baseline → passed+note); report snapshot tests on a fixture `results/` tree; rebuild-equivalence test.

**Demo:** a push that grows ROM 2% fails `rom-growth`; the report shows the delta, baseline commit and why.

### Week 7 · Hardening, docs, sample project, demo

- `examples/zephyr-hil-demo`: Zephyr app with ztest unit tests (Twister on native_sim), HIL boot-banner + GPIO loopback test (loopback wired between two DK pins, read via console shell commands since the `gpio` driver is Phase 2a), and a timing measurement with a limit; `lab/stations.yaml` for the reference bench.
- Docs: README quickstart (pip install → first HIL run < 60 min), plan/inventory/record format references generated from schemas plus prose, bench guide (tested uhubctl hub model, J-Link install), trusted-lab security statement, concept-mapping page (incl. the `broken` meaning difference vs Allure).
- Hardening: signal handling for Ctrl-C in `jigworks run` (always teardown), disk-space and stale-lock recovery, log rotation, `jigworks lab check` messaging for common setup errors (udev permissions, ModemManager grabbing serial ports, uhubctl permissions).
- Soak: start the 100-consecutive-run audit (criterion 2) on the bench; script in `tests/bench/`.
- Stranger test: someone outside follows the README on a fresh machine; time it.
- Demo video.

---

## 5. Testing strategy

| Level | What | Where it runs |
| --- | --- | --- |
| Unit | Parsers, models, selectors, units, validators, gate grammar, state machine, queue, matcher | Every CI run, < 1 min |
| Integration (fakes) | Engine, executor, daemon, leases, retries, report on fake drivers with fault injection | Every CI run |
| E2E QEMU | Real `west build` + QEMU provider + Twister native_sim on the sample app | CI job in a Zephyr SDK container (nightly + on `main`) |
| Bench | Success criteria 2 and 3: soak runs and scripted unplug drills on the reference bench | Manual / bench host cron, results kept as Jigworks runs |

Fakes are part of the product (spec: "accept community drivers with tests on fake hardware"), so `drivers/fake.py` is documented and public.

---

## 6. Success-criteria traceability

| Criterion | Delivered by | Verified by |
| --- | --- | --- |
| 1. pip install → passing HIL run < 60 min | `init`, `lab check`, README, bench guide (wk 7) | Timed stranger test (deferred to Phase 2; see decision 0003) |
| 2. 100 runs, no lab failure reported as `failed` | Typed driver errors + built-in diagnosers (wk 3), canary/retry (wk 5) | Soak script + hand audit of every non-pass |
| 3. Unplug → `broken` + station diagnosis, re-queued, station `suspect`/`quarantined`, port off | `device_gone`, retry, state machine, teardown (wk 4–5) | Fake scenario test in CI + bench drill (10 repetitions) |
| 4. `run` and daemon produce equivalent records | Single `Engine` (rule 1) | Integration test diffing records modulo ids/timestamps |
| 5. Formats documented and versioned | Pydantic models → `schemas/`, format docs (wk 1, 7) | Schema freshness test; a reviewer adopts the formats without reading code |

---

## 7. Critical path and risks to the schedule

- **Critical path:** plan model → executor/testkit → leases/daemon → health/retry → gates/report. Weeks 2 (drivers) and 3 (QEMU) can overlap partially; bench hardware should be on the desk before week 2.
- **Highest schedule risks:**
    - *Real-hardware quirks* (uhubctl hubs that don't really cut power, serial ports renumbering, J-Link install friction). Mitigation: buy the bench in week 0, use `/dev/serial/by-id`, test the hub model first.
    - *QEMU provider launching outside the build dir* (D5). Mitigation: fall back to running from the retained build dir in the POC.
    - *Teardown under every failure mode.* Mitigation: rule 6 (parent-owned teardown) and the crash/unplug tests land with the feature, not in week 7.
    - *Index pulled forward to week 4* shifts some week-6 work earlier; week 6 then focuses on gates and report.

---

## 8. Beyond the POC (sketch)

Ordered by dependency; each phase starts only when the previous gate is met, and ends with a `docs/decisions/` inspiration review.

**Phase 2a · Team-ready (~4 person-months)**: detailed in [phase2a_plan.md](phase2a_plan.md).

1. Postgres CI matrix for the data-access layer (start of phase, so backend-specific SQL is caught early).
2. Remote station agent: `jigworks agent`, HTTP + WebSocket, OpenAPI/JSON Schema from the same models; the `Station` handle gains a remote implementation behind the same protocols.
3. `gpio` (libgpiod) and `meter` (PPK2) drivers; monitors; marginal limits; checkpoints and subtests.
4. Expose the UDS API over TCP with tokens: `POST /runs`, `/jobs/{id}`, `/stations`, `/leases`; webhooks; cron schedules (`croniter`).
5. Adapters: commit status (GitHub/GitLab/Forgejo, `incomplete` → pending), PR comment, chat.
6. `repro`, `drain`, interactive `lab lease` (Python shell with handle), `override`, `triage link`, categories file, known issues.
7. Trust levels + per-commit approval; driver guardrails (refuse fuse/option-byte/debug-lock writes); teardown reflash.
8. pytest plugin; `jigworks mcp`.

**Phase 2b · Linux and simulation (~4–5 person-months)** — `topologies` in the plan; test kit on native_sim; BabbleSim provider (`ble`, `ieee802154`) with FIFO cleanup verification; simulated `ip` fixtures (TAP/bridge/netem/services); worker health; Yocto builds via kas; `storage` (SD mux) and `shell` (SSH) drivers; boot strategy state machine; ptest and oeqa runners; lease reuse.

**Phase 3 · Multi-lab service (~6–9 person-months)** — coordinator as a separate service that never runs project code; PostgreSQL in production; OIDC + roles; audit log; test sandboxing; secrets scoping; IP mixed topologies; Renode; physical network fixtures; `jigworks submit`.

The POC choices that keep these cheap: SQLAlchemy Core from day one, the UDS HTTP API as the seed of the REST API, driver protocols that are transport-agnostic, plan models that already reserve `topology`, per-node `provider`, marginal limits and record fields for seed/provider.
