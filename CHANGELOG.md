# Changelog

Versions are git tags (`vX.Y.Z`); the package version comes from them.

## Unreleased

### Changed

- Groundwork for Windows bench hosts: what differs between operating systems (file locks,
  whether a process is alive, default directories) is in one place, `hillab.util.hostos`. On
  Windows, the home defaults to `%LOCALAPPDATA%\hillab`, and `hillab daemon`, `hillab run`
  and a worker (`hillab worker`, or `hillab agent` with `--builds`, `--runs` or `--sandbox`) say
  they run on Linux or macOS instead of failing. Text files are read and written as UTF-8
  everywhere, and the CLI's output is UTF-8.

- A flash or power tool that times out, or whose attempt is stopped, is stopped with everything it
  started (`west flash` -> nrfutil -> JLink) on Windows too: it runs in a Job Object there, as it
  runs in its own process group on Linux and macOS.

- CI runs the agent-side suite on Windows (`windows.yml`): ruff, an import smoke test, and the
  tests of drivers, ports, placement, stations and the CLI's client commands. It must pass for a
  release. Tests that need Linux or macOS are marked `posix_only`.

- Stations on Windows: a console's `port` can be a COM port (`COM5`), as well as `usb:<serial
  number>`, which finds the COM port by its USB serial number. A Windows agent reports serial, USB
  and probe access. Tools are found by their Windows names, including in SEGGER's and nrfutil's own
  folders (`JLinkExe` is `JLink.exe`). `hillab lab console` works there. A uhubctl station on
  Windows fails `hillab lab check` with the reason (libusb can't switch hub port power there).

- `examples/driver-shelly`: `power.shelly` takes `powers_console` (default true), as uhubctl does:
  false when the board's console bridge is powered by the bench host, like the FRDM-IMX93's, so
  the console keeps reading while the plug is off. The plug's RPC calls send compact JSON with
  spaces as `%20`; the plug kept a `+` literally, so a Wi-Fi name with a space came out wrong.
  Checked on a real Shelly Plug US Gen4 powering the FRDM-IMX93.

- `examples/driver-shelly`: switching the plug waits up to 2 s for it to report the new state.
  The plug can report its old state for a moment after a switch, which failed a lease with
  `power_failed` ("switch:0 is still off") once in a run.

- The dashboard's lab graph scales to many stations and labs. It starts at the coordinator, with
  a branch to each agent and worker (dashed blue while its link is lost). Each lab is a zone
  that folds to one line with its counts, and each agent sits beside compact tiles for the
  stations it serves. Workers have their own rows, with what each takes and the jobs running on
  it. A filter above the graph and the table narrows the stations by name, board, agent or
  holder, and by state; it is kept in the page's address.

### Fixed

- On Windows: `hillab login` saves its credentials instead of failing (there is no
  `os.fchmod`). `hillab check` and placement no longer fail importing `termios` through the
  QEMU provider. `hillab lab detect` says to give ports by hand (`COM5`, `usb:<serial>`)
  instead of failing on Linux paths. The fake drivers work: their state file is retried
  through Windows' sharing violations, a canary banner matches a Windows image path, and
  GPIO edges in one tick of Windows' coarse clock keep distinct times.

- `hillab agent` no longer stops with a PermissionError when it starts in a directory it can't
  read (a container's working directory owned by another user). It looks for `./lab` there
  only when it can.

- A build whose plan names no Zephyr or ESP-IDF version uses the environment adopted with
  `hillab env adopt` when the machine has none that `west`, `$ZEPHYR_BASE` or `$IDF_PATH` would
  find. A worker in a container needed `ZEPHYR_BASE` set by hand before.

## 0.18.0 (an open extension model)

HIL Lab can now be extended from outside packages in every place it was built to vary:
drivers, runners, plug-ins, simulation providers, build systems, report exporters, and the
services a coordinator talks to (forges, chat, sandboxes, secret stores, audit sinks, mirrors).
Each group is a Python entry point group with an API version, `hillab extensions` lists what's
installed, and a plan passes settings to a test's runner, a variant's provider or a build's
system with `with:` ([Extending HIL Lab](https://hillab.run/docs/extending/)). The docs are
reorganized around it.

Two changes can break a CI job or a plan; both are under Changed:

- `hillab submit`'s exit codes now match `hillab run`'s, with 4 for a run with no result yet.
- A plan variant no longer takes `machine:`.

### Added

- `hillab extensions` lists the drivers, runners, plug-ins, kinds and backends installed here, with where each
  comes from (a package and its version, or a module path), its API version, a driver's
  maturity and whether a plug-in is active, and any that didn't load, with the reason.
  `--json` gives `hillab.cli.extensions/1`. `hillab lab drivers` is unchanged.
- Every extension (a driver, runner, plug-in, kind or backend) can say which API version of its group it was written for,
  with an `api` attribute (decision 0029). Without one, an extension is taken to be at version
  1, the current one. One at a version HIL Lab doesn't support doesn't load, and
  `hillab extensions` says why.
- Each plug-in hook's signature is a Protocol in `hillab.extensions`, so pyright can check a
  plug-in against them. A plug-in's public method that isn't a hook is logged as a warning
  when it loads, which catches a misspelled hook.
- A test can give its runner settings of its own in `with:`, beside `runner:`. A runner declares
  them with a pydantic `Settings` model, and `hillab check` reports a bad value, a missing
  setting or one the runner doesn't have, naming the test, the runner and the setting. The
  runner reads the checked settings, defaults filled in, with `spec.settings_as(self.Settings)`.
  A `with:` for a runner without `Settings`, as the built-in ones are, is an error.
- `examples/runner-tap`: an outside runner package that runs a command and reads its TAP
  output, with two settings (`file`, `todo`).
- A driver can list the USB devices it recognizes in `usb_ids`, as `(vendor, product,
  family)`. `hillab init` uses them to find boards, and its udev rule lets the `dialout` group
  open each device a driver names by product. The ESP32 USB-serial bridges are now the esptool
  driver's entries and the nRF DK's J-Link the west driver's, so `hillab init` finds the same
  boards as before.
- Forges and chat services are open to plug-ins: a package registers a forge client in the
  `hillab.forges` entry-point group, or a notifier in `hillab.notifiers`, under the `kind` that
  `config.yaml` names. HIL Lab's own (github, gitlab, gitea, forgejo; slack, matrix, zulip,
  ntfy) register the same way. A `kind` that isn't installed is a config error that lists the
  ones that are. `notify:` rooms take `options:` for a plug-in notifier's own settings.
- The sandbox, the secret store, the audit log and the mirror each choose a backend by name:
  `sandbox.backend` (`oci`), `secret_store.backend` (`files`), `audit.backend` (`files`) and
  `store.mirror.backend` (`s3`), each with `options:` for a plug-in backend's own settings.
  Plug-ins register backends in `hillab.sandboxes`, `hillab.secret_stores`, `hillab.audit_sinks`
  and `hillab.mirrors`. The defaults are the existing implementations, so existing
  `config.yaml` files work unchanged.
- A new page, "Writing plug-ins", covers plug-ins, their main hooks and each backend group.
- `hillab report --format junit` writes one run's results as JUnit XML (`junit-<run-id>.xml`)
  for CI systems that read it, such as GitLab and Jenkins. Each test job is a `<testsuite>` and
  each case a `<testcase>`: `failed` is a `<failure>`, `broken` an `<error>` typed with its
  diagnosis code, `skipped` a `<skipped>`. `--run` picks the run (default: the newest). Other
  formats can be added by any installed package, under the `hillab.reporters` entry point group.
- A `notify:` room can ask for more events: `run_passed`, `run_failed`, `run_incomplete` and
  `run_error` for every finished run on its branches, and `suspect` and `drained` for stations.
  A run sends a room one message at most, so a room with both `main_failed` and `run_failed`
  gets a failure once. The default stays `main_failed`, `main_fixed` and `quarantined`. A
  plug-in's publisher can have `station(station, state, detail)` to hear about station states;
  one without it still gets `quarantined`.
- `hillab submit --junit PATH` writes the finished run's results as JUnit XML, fetched from the
  coordinator, so a CI job that doesn't keep the results can still show them. A file that
  can't be fetched is a warning; the exit code is still the run's. `hillab report --format
  junit --url URL --run R` fetches one run's file the same way. Both use the new
  `GET /runs/{run_id}/export/{format}`, which runs an installed exporter on the coordinator
  and needs the `read` scope for the run's project.
- A flash or console driver can give `dut.shell` its own way to the board (adb, telnet) with a
  `shell_transport()` method. It comes before SSH and the console, which are chosen as before.
- A plug-in from another package takes settings under `plugins:` in `config.yaml`, keyed by its
  name. It declares them with a pydantic `Settings` model and reads them with
  `config.plugin_settings(name)`. A bad value, a key the model doesn't have, settings for a
  plug-in without `Settings`, or an entry for a plug-in that isn't installed stops `config.yaml`
  loading, with the error at `plugins.<name>.<key>`. An entry for a plug-in `HILLAB_PLUGINS`
  leaves out isn't checked. HIL Lab's own plug-ins keep their sections, so existing
  `config.yaml` files mean the same. `hillab extensions --json` says whether each plug-in has
  `Settings` and an entry.
- Simulation providers are open to plug-ins: a package registers one in the
  `hillab.providers` entry-point group, under the name a variant's `provider:` uses. HIL Lab's
  own (`lab`, `qemu`, `native_sim`, `bsim`) register the same way. A provider declares its kind,
  what it needs from the host, the targets it runs, and whether it opens several nodes and
  which media. `hillab extensions` lists providers.
- A variant can give its provider settings in `with:`, beside `provider:`. `hillab check`
  checks them against the provider's `Settings` model and reports `provider_settings`. bsim's
  `sim_length` is its one setting; `sim_length` on the variant still works, and setting it in
  both places is an error.
- Build systems are open to packages: a package registers one in the `hillab.build_systems`
  entry-point group under the name a build's `system:` uses, and HIL Lab's own (`zephyr`,
  `esp-idf`, `yocto`) register the same way. `hillab check` reports a `system` that isn't
  installed (`unknown_build_system`) and lists the ones that are. A build system can declare a
  `Settings` model for a build's `with:`, which `hillab check` checks (`build_settings`) and
  the system's command gets. The built-in systems take no settings. `hillab worker --builds`
  offers any installed system.
- A build system can have environments of its own, as Zephyr and ESP-IDF do: an
  `environment_kind` says how one is found, adopted, checked against the plan and recorded.
  `hillab env adopt`, `env list`, `env show` and `env diff` work with them.

### Changed

- `hillab submit`'s exit codes match `hillab run`'s: an `incomplete` run exits 3 (was 2), and a
  timeout, an unreachable coordinator or a run waiting for approval exits 4 (was 3, or 2 for
  approval). A CI job that tells these apart needs updating.
- The `probe-rs` flash driver is no longer experimental: it flashes the reference bench's
  nRF52840 DK and nRF5340 DK.
- A plan variant no longer takes `machine:`. Nothing read it; a plan that sets it now fails
  `hillab check` with an unknown key. A Yocto build's `machine:` is unchanged.
- Every active plug-in with a `publisher` now publishes a run, where before only the first one
  did. One that fails doesn't stop the others, and its error is reported with theirs.
- Each driver slot is one entry in a table in `hillab.station.drivers.slots`, which the driver
  registry, the inventory check and the agent read, in place of five separate lists. The slots, the instrument kinds and the operations an agent runs are unchanged.
- Login providers are one class per kind, each with its own config checks and allow-list rules.
  `github` and `oidc` are still the only kinds, and their behaviour is the same.
- A provider that isn't installed is reported by `hillab check` as `unknown_provider`, with the
  installed ones listed, where it was a schema error. A QEMU that won't stop at teardown is
  reported as `still running after teardown: QEMU`, in the simulators' wording.
- The attempt spec carries the provider's settings in `provider_settings`. It still writes
  `sim_length_s` and `qemu_command` for workers a version behind.
- The differences between Docker and Podman (how each reports a rootless engine and its
  architecture, and whether it can read an image's config from a registry) are a class per
  engine, so another engine with Docker's command line is one more class. Nothing changes for
  Docker or Podman.
- A plan's `runtime.engine` is checked against those engine classes when the plan loads, in
  place of a fixed list, and an unknown name's error lists the known ones. A worker's
  `--sandbox` engine is checked against the same classes. `docker` and `podman` are still the
  two there are, so no plan changes.
- Environments belong to the build system that uses them. Zephyr's and ESP-IDF's work as
  before: the plan's `zephyr:` and `esp-idf:`, the environment records and their keys are
  unchanged. In the provenance schema, an environment's `kind` is now any string.

### Fixed

- `examples/ble-link`'s `hr-link` failed now and then on the boards (a notification period of
  0.88 s): a USB serial stall at the bench host held one notification back, and the test timed
  only the first and last of nine. It now takes the median slope over 17 notifications on the
  boards (9 on BabbleSim), which a stall doesn't move.
- `examples/zephyr-hil-demo`'s `stability` waits 5 s for each `pong`, not 2 s: switching power
  on another port of the same USB hub can hold a console up for over 2 s.
- Drivers find the tools they run (pyocd and others) next to HIL Lab's own Python when they
  aren't on `PATH`, as west already was. A `uv tool` or pipx install keeps its extras' commands
  there, so the pyocd driver failed with "pyocd not found on PATH" unless a venv was activated.
- Messages about a missing extra (`mcp`, `pyocd`, `esptool`, `hardware`) give the command for
  the install that's running: `uv tool install` with the extras and `--with` packages already
  installed, `pipx inject`, or `uv pip install` / `pip install` in a virtualenv.

### Docs

- [hillab.run](https://hillab.run/) has a landing page, and the documentation moved to
  [hillab.run/docs](https://hillab.run/docs/). Links to the old paths, such as
  `hillab.run/quickstart/`, now end on a page that points to the new address. The landing
  page's source is `website/`.
- The docs are reorganized. New pages: "Config format" (every `config.yaml` key, with its
  default and the guide that explains it), "Labs and fair share", "Storage and backups" and "The
  audit log", split from "Running a lab", which is now the operator's day-to-day guide. The
  extension pages have their own section, "Extend HIL Lab", and the five "Writing ..." guides
  follow one layout. Topics explained on several pages now have one home (station states, token
  scopes, `with:` settings, installing extensions, pytest fixtures, simulation details). New
  sections cover diagnosers and exit codes. Fixed: the reverse proxy example mounted the API under
  `/api`, which breaks logins (one root-mounted example now, in "Deploying a coordinator"), and
  the guides' `uv tool install hillab --with ...` dropped the `hardware` extra and earlier
  packages.
- Every page was checked against the code. Among the corrections: the commands page lists every
  command (`hillab audit` was missing) and their current options; the override rules, BabbleSim
  (x86-64 Linux, or a container) and simulated networks in "Running a lab"; the inventory's
  lookup order, `*.yml` files, `schema_version` and canary timeout; how a plug-in's
  single-answer hooks pick an answer; and exit code 2 of `hillab submit`. The glossary gains
  entries for build systems and extensions. The HTTP API reference and `--help` texts no longer
  cite internal design notes. The record format's example is a real pytest record; the fair-share
  order says that station time counts per `share`; the dashboard lists the `measuring` link
  state.
- A new page, "Extending HIL Lab" (Reference), covers the three kinds of extension, how
  HIL Lab finds and loads them, the API version, plug-in hooks, `HILLAB_PLUGINS` and
  `hillab extensions`.
- "Extending HIL Lab" lists `stored_credential` and `mirror_status` among the hooks that take
  one answer, with why.
- New page "Writing runners" (Reference): how to write, package and test a runner, how its
  results are blamed, and its settings. The plan format describes `with:`.
- New page "Writing providers" (Reference): how to write, register and test a simulation
  provider and its settings. "Simulation and multi-node tests" lists the built-in providers,
  and the plan format describes a variant's `with:`.
- New page "Writing build systems" (Reference): the build system class, its command,
  artifacts, sizes, toolchain pins, settings and environments, and how to package and test
  one. The plan format describes a build's `with:`.
- The docs site at [hillab.run/docs](https://hillab.run/docs/) uses HIL Lab's design language, as
  the dashboard does: the aisle-yellow header with the wordmark, Archivo and Atkinson Hyperlegible
  (self-hosted: the site no longer loads Google Fonts), square ink-outlined tables, code and
  admonitions, and the current page marked in yellow. The tokens, fonts and logo come from
  `design/` at build time.
- The documentation is rewritten and reorganized around what readers do: get started, your
  project, run a lab, and reference. New pages: "How HIL Lab works", and a contributing guide
  (`CONTRIBUTING.md`). The README is shorter and points to the site.
- Design decisions, phase plans, the specification, audits and drill evidence moved from
  `docs/` to `notes/` and are no longer published on the site. The early-adopter page is
  folded into "Running a lab", and the demo runbook moved to `tests/bench/demo.md`.
- A glossary (Reference, Glossary) defines every term the docs use, grouped by topic, with
  the status words for jobs, runs and stations.
- The docs cover Zephyr, ESP-IDF and Yocto evenly: a Platforms section with an overview and a
  comparison table, a new Zephyr page, and platform tabs in the quickstart, the test guide, the
  plan format's example and the bench guide (choosing one sets it on every page).
- uv is the default in the docs, with pip and pipx alongside in tabs: a new "Install HIL Lab"
  page (extras, test dependencies and driver packages with `--with`, pinning HIL Lab in a
  project with `pyproject.toml` and `uv.lock`, finding west, upgrading, running as a service),
  `uvx hillab submit` in the CI example, `uvx` in the MCP client configuration, and a uv
  install for the system service that keeps its Python readable by the `hillab` user.

## 0.17.0 (Jigworks is now HIL Lab; Phase 4 M0 to M6)

**Jigworks is now HIL Lab** (`hillab`), and this is its first release under the new name:
`pip install hillab`. The project grew from a CI service into a hardware-in-the-loop lab, and
the name says so ([why, and what changed](https://hillab.run/docs/name/)). The package, the `hillab`
command (and `hil` for short), `hillab.yaml`, `HILLAB_*` environment variables, the `hillab` home
and config directories, plug-in groups, headers and token prefixes, the GitHub organization
`hillab-dev`, the container image `ghcr.io/hillab-dev/hillab` and the docs at
[hillab.run](https://hillab.run) all carry it. The old names aren't read any more: to move an
install, follow [what changed](https://hillab.run/docs/name/). The `jigworks` package on PyPI gets no
further releases.

It also brings Phase 4's milestones M0 to M6 ([decision
0019](https://github.com/hillab-dev/hillab/blob/main/notes/decisions/0019-hardware-loop-identity.md): HIL Lab is a hardware loop; the
CI service is optional and pluggable):

- **M0**: the docs say what the code does.
- **M1**: a small core with plug-ins for the service: login, secrets, publishing, fair share,
  the store mirror, workers and the forge.
- **M2**: open drivers, registered by any installed package; Shelly power and metering is the
  first outside one.
- **M3**: agent protocol 3, with streamed, resumable uploads and link quality. Work on a remote
  board from your laptop: console, shell, flash and port forwards. A live dashboard.
- **M4**: flaky tests and known issues, first-class.
- **M5**: the test kit finished, and pytest fixtures for hardware tests.
- **M6**: the demo run end to end from a laptop, and an API safe to put on the internet.

The first drivers of M7 (hardware breadth) are here too, marked experimental: `probe-rs` flashing
and an `rtt` console.

Upgrade the coordinator and every agent together: the agent protocol changed.

### Changed (breaking)

- Over TCP the API has no `/docs`, `/redoc` or `/openapi.json` (decision 0027, Phase 4 M6): it
  may face the internet. The document is still `schemas/openapi.json`.
- `POST /hooks` answers `401` with one message whether the repo is unknown (was `404`), has no
  `webhook_secret` (was `403`) or the signature is wrong; the coordinator's log says which.

- The test kit's `PhaseResult` matches OpenHTF's (decision 0025, Phase 4 M5): `STOP` ends the
  test **and fails it** (it used to end it quietly), and `FAIL_AND_CONTINUE` fails a phase and
  goes on. `FAIL` stays: the phase fails and the rest of its scope is skipped.
- The examples' hardware tests are pytest (decision 0025). In `examples/zephyr-hil-demo`,
  `smoke` is the pytest test and `smoke-kit` the test kit's; `smoke-pytest` is gone. Gates that
  named a kit phase (`idle_current.idle_current`) name the measurement alone.
- A plan's `runner:` is any registered runner's name; one that isn't installed is a
  `hillab check` error (`unknown_runner`, was `unsupported`).
- Records are format v2 and the index is at version 4 (decision 0024, Phase 4 M4): v1 records
  are still read, with the new fields at their defaults; a daemon migrates its index on start.
  The report no longer judges flakiness itself (passed and failed on the same artifact): it
  shows the verdict stored when each job ended.
- A station's fault rate counts only its own faults (board and bench). A job its agent's link
  broke (`agent_unreachable`, `agent_stopping`, or a teardown that couldn't reach the agent)
  counts against the agent instead, so a network drop no longer quarantines a healthy board.
- The agent protocol is version 3 (decision 0022, Phase 4 M3): uploads are streamed and
  resumable (`Upload-Offset`, `Content-Range`), the tunnel carries ping frames, and agents serve
  TCP forwards. Upgrade the coordinator and every agent together.
- The station proxy and its grants moved from the `workers` plug-in to core
  (`hillab.remote.proxy`, `hillab.remote.grants`); the old names are gone.
- The agent protocol is version 2 (decision 0021): one generic call per slot and per
  instrument replaces the per-operation routes, and the console moves to
  `/leases/{id}/streams/console/{role}`. Upgrade the coordinator and every agent together.
- An inventory whose driver settings are wrong (a bad value, a missing setting) no longer
  loads; a setting a driver doesn't have is a warning. An instrument's `kind` other than
  `meter` or `instrument` no longer loads (it was ignored).
- `make_power`, `make_flash`, `make_gpio`, `make_meter`, `make_console` and `EXPERIMENTAL` are
  gone: `hillab.station.drivers.make(slot, ...)` and the registry replace them.
- Modules moved (decision 0020, Phase 4 M1): the optional service under `hillab.service`
  (`auth`, `audit`, `secrets`, `store`, `ops`, `fairshare`, and `workers`: the old
  `remote.jobs`/`sandbox`/`egress`/`relay`, `sched.grants`, `api.proxy`); integrations under
  `hillab.integrations` (the old `adapters`, `triggers.trust`, `api.webhooks`, and
  `mcpserver` as `integrations.mcp`). The git mirror, poller, schedules and githook are core in
  `hillab.git`; `auth.principal` is `hillab.principal`; `adapters.http` is `util.http`.
  Code that imports HIL Lab modules must follow; the CLI, config and API don't change.
- `Index.rebuild(audit_dir=...)` is now `plugin_dirs={"audit": ...}`.
- `secrets.deliver`, `secrets.redact` and `secrets.leftovers` are core (`hillab.secrets`);
  `leftovers.recover(home, source)` takes the broker's source instead of the config.
- The plan schema no longer accepts what was declared but never built: provider `renode`;
  media `ieee802154`, `uart`, `wifi` and `cellular`; `events.<event>.fail_fast`. A plan using
  one now fails `hillab check` with a schema error instead of a warning or a later refusal.

### Added

- An `rtt` console driver (experimental, decision 0028): SEGGER RTT through the board's debug
  probe, with pyOCD. It finds the control block by scanning RAM, attaches again after every
  flash, reset and power cycle, and lets go of the probe while the board is off or a flash driver
  on the same probe runs. On the bench, an nRF52840 DK's RTT-only canary passes through its agent.
- A `probe-rs` flash driver (experimental, decision 0028): J-Link, CMSIS-DAP and ST-Link probes
  through the probe-rs CLI. On the bench it flashes the nRF52840 DK, the nRF5340 DK and the
  FRDM-MCXA153 through their agents. `allow_erase_all` lets it unlock a protected chip; an image
  the chip can't hold is `bad_image`, the code's fault.
- `hillab check` warns (`zephyr_python`) when the Python running it is older than the Zephyr
  it builds with accepts (`PYTHON_MINIMUM_REQUIRED` in its `cmake/modules/python.cmake`), before
  `west build` refuses it. The README asks for Python 3.12+, Zephyr 4.5's minimum.
- `dut.boot_to_shell()` for pytest tests on a Linux node: powers it on and boots it to a root
  shell, as the `ptest` runner does, then `dut.shell` (decision 0027, Phase 4 M6).
- `tests/bench/demo.py`: the demo, run and checked end to end from a laptop (decision 0027).

- The dashboard's lab view shows workers, the machines that build and run tests but serve no
  station: in the graph and in a **Workers** table, with what each takes, its link and the
  builds and tests running on it now. A QEMU, `native_sim` or BabbleSim test, which takes no
  station, shows on its worker while it runs. A run's log names the worker a test went to
  (`job_worker`), and the event stream's jobs carry it as `agent` (decision 0026, M5b).
- Runners open to plug-ins (decision 0025): a package registers a class under the
  `hillab.runners` entry point group, and the plan names it as `runner:`. The built-ins
  register the same way.
- The test kit, finished (decision 0025): `@phase(timeout="30s")`; measurements with
  dimensions (`Measurement("rssi").with_dimensions("channel")`,
  `t.measure("rssi", -61, channel=11)`), each point judged by the limits and tabled in the
  report; `params:` on a test and its variants, read as `t.params` and kept on the record.
- pytest fixtures for hardware tests (decision 0025): `measure` (limits, marginal bands,
  `equals`, `matches`, `dims`), `attach`, `monitor` (`with monitor("vbus", read, min=4.75):`),
  `subtest` (`with subtest("wifi"):`, a failure inside fails the test and it goes on),
  `params` and `node`, beside `dut`, `station` and `hillab`.
- `dut.shell` on Linux nodes (decision 0025): `rc, out = dut.shell.run("uname -r")`,
  `run_ok`, `put` and `get`, over SSH when the station has a network link to the board, else
  over the console; on a remote station the agent runs it. An ssh, scp or oe-test timeout now
  kills what they started too.
- A gate's `measurement` with `test:` may be a name alone (`measurement: idle_current`), and
  splits at the last dot, so pytest phases (`test_power.py::test_idle_current`) work.
- pytest is a dependency: `runner: pytest` used to need it installed separately.
- Flaky tests, first-class (decision 0024, Phase 4 M4): a test that passed and failed on the
  same commit within the plan's window (`flaky: { runs: 20, days: 14 }`, per test too) is
  stored `flaky` with the runs that disagree, and so is each case that did (`flaky_cases`); a
  pass on retry is `retried_pass`. `hillab history`, `GET /history`, the report (a flaky rate
  by week, every attempt of a job) and the dashboard show it.
  [Flaky tests](https://hillab.run/docs/flaky-tests/).
- `known_issues:` in the plan mutes a failure with an issue, an owner and an expiry (at most 90
  days): it still runs and is recorded `failed` with `muted: <issue>`, and gates count it
  neither way until the date passes. `hillab check` warns a week before.
- A station diagnosis has a `scope`: `board`, `bench` or `link`. `GET /status` gives each agent
  its `link_faults` over the last day.
- The live dashboard (decision 0023, Phase 4 M3b): the coordinator serves `/ui` on its API
  listener, with the lab, the queue, recent runs and each station kept up to date, and drain,
  undrain, requalify and cancel where your credential allows. Sign in with your login or a
  token; `dashboard: {enabled: false}` turns it off.
  [The live dashboard](https://hillab.run/docs/dashboard/).
- `GET /events`: the lab's changes as server-sent events (a snapshot, then station, agent,
  queue, run and job events), and `hillab events [--url]` to print them.
- `POST /runs/{id}/cancel` (scope `submit`): a queued run leaves the queue; a running run's jobs
  stop and end `skipped` (`cancelled`), and its stations run their canaries. Audited as
  `run.cancelled`.
- `GET /me`: who the credential is and where it may submit and operate stations.
- Working on a board from your laptop (decision 0022, Phase 4 M3):
  `hillab lab lease <station> --url <coordinator>` leases a coordinator's station from any
  machine (`hillab login` or a `lab` token) and drives it through the coordinator's station
  proxy with the lease's own token; `--hold` keeps it for other terminals. New commands use the
  held lease: `hillab lab power|reset|console|flash|forward <station>`. `lab console` is
  interactive (Ctrl-] leaves, `--log FILE`); `lab flash` uploads the image (with a disk image's
  `.bmap`); `lab forward 2222:22` carries a local port to a port the inventory's new
  `forward: {address, ports}` allows. Such a lease runs its station's canary at the end only if
  it flashed or forwarded, and ends after `leases.idle` (30m) unused.
  [Working from your laptop](https://hillab.run/docs/remote-access/).
- Link quality (decision 0022): the coordinator pings each agent's tunnel every 2 s and keeps
  RTT, jitter and loss, shown in `hillab status` and `GET /agents`. Each hardware attempt's
  record has `environment.link` (per agent, over the attempt), and a `link_jitter` note when
  jitter went over the console's playout buffer; the report's test page shows it.
- Uploads to agents stream from disk and resume after a dropped link, instead of being held in
  memory (audit 6.3).
- Open drivers (decision 0021, Phase 4 M2): drivers register in the `hillab.drivers`
  entry-point group as `<slot>.<name>`, HIL Lab's own included, so any installed package can
  add one; an inventory may also name a `module:Class` path. A driver declares its slot,
  maturity, settings (checked when the inventory loads) and its own diagnosis codes.
  `hillab lab drivers` lists what's installed. [Writing drivers](https://hillab.run/docs/writing-drivers/).
- Instruments by id: `dut.instruments["id"]`; an instrument's `kind` is `meter` or `instrument`
  (any other bench instrument, calling what its driver offers).
- `lab show` and `lab check` name the drivers a remote station's agent lacks; `lab check`
  fails a station whose driver won't open and checks the rest (it ended in a traceback).
- `examples/driver-shelly`: the first outside driver package, power and a meter for a Shelly
  Gen2+ smart plug.
- Plug-ins (decision 0020): the `hillab.plugins` entry-point group, active when installed
  and configured; `HILLAB_PLUGINS` (`none`, or a list of names) limits which load. The audit
  log is the first: core emits events through `hillab.audit`, and the `audit` plug-in keeps
  them (its sink, tables, `GET /audit`, `hillab audit`).
- Secrets are a plug-in too. Core keeps how a value reaches a process and is redacted
  (`hillab.secrets`); the `secrets` plug-in keeps where values come from and who may have
  them (store, bindings, `/secrets`, `hillab secret`). Without it, a job that names a secret
  is broken with `secrets_not_configured`, and an attempt a stopped daemon left unredacted is
  removed at start.
- Publishing is a plug-in as well: `publish` (forge statuses, the PR comment, chat), active when
  a repo has `forge:` or `notify:` names rooms, and `gitnotes` (`adapters: {git_notes: true}`).
  Core publishes nowhere without them.
- Fair share is a plug-in (`fairshare`), active with `scheduling.fair_share` (the default).
  Without it, runs are admitted by priority, then oldest first. With `fair_share: false`,
  `/status` no longer has a `share` entry.
- The store's S3 mirror is a plug-in (`mirror`), active with `store.mirror`; it adds
  `hillab store pull`. What a home keeps, its store id and rebuilding the index stay core
  (`hillab.store`, formerly `hillab.service.store`).
- Liveness and readiness are core (`hillab.health`: `/healthz`, `/readyz`, sd_notify,
  `hillab health`); the audit log adds its `audit` readiness check. `hillab backup` and
  `restore` are the `ops` plug-in's, and `hillab mcp` the `mcp` plug-in's.
- Login is a plug-in (`auth`), active with `auth:`: OIDC, sessions, people's roles, `/auth/*`,
  and `hillab login`, `logout`, `whoami`, `session`. The access rules stay core
  (`hillab.policy`, formerly `hillab.service.auth.policy`; decision 0020, section 10).
- Workers are a plug-in (`workers`, active whenever installed): the station proxy and attempt
  grants, and `hillab agent --builds/--runs/--sandbox`. `JobError` is core's
  (`hillab.remote.protocol`).
- Pull requests and webhooks are a plug-in (`forge`), active when `config.yaml` lists repos:
  who wrote a PR head, `/hillab approve` comments, and `POST /hooks`. Without it a PR head runs untrusted and waits for `hillab approve`.
  Approvals stay core (`hillab.sched.approvals`), and so does `norm_url`
  (`hillab.util.urls`).
- `sched/engine.py` is split (decision 0020, section 6): the run loop stays, and environments,
  station picking, builds, attempts, attempt secrets and lease reuse are modules of functions
  taking the engine (`sched/environments.py`, `picking.py`, `builds.py`, `job_attempts.py`,
  `attempt_secrets.py`, `holds.py`); the run's state is in `sched/runstate.py`.
  `hillab.sched.engine` still exports `Engine`, `RunRequest`, `RunError` and the other types
  imported from it.
- `sched/daemon.py` is split the same way: agents and tunnels (`sched/agents.py`), interactive
  leases (`leasing.py`), the dispatch, schedule and poll loops (`loops.py`), approvals
  (`approvals.py`), and the index's writer lock (`writer_lock.py`). `Daemon` keeps its public
  methods. `WriterBusy` and the other writer-lock errors are imported from
  `hillab.sched.writer_lock`, `ApprovalError` from `hillab.sched.approvals`.
- `records/index.py` is split: the tables (`records/schema.py`), writing records
  (`ingest.py`), the history queries (`queries.py`) and the rebuild (`rebuild.py`). The queue,
  leases, station state and the poller's refs moved to `sched/state.py` (`SchedState`, on the
  index's database; `Daemon.state`). `Index` keeps its other methods.
- `create_app` (`api/app.py`) is split: every core route is a router's (`api/run_routes.py`,
  `station_routes.py`, `agent_routes.py`), the access checks are `api/access.py`
  (`make_access`) and the models `api/models.py`. The OpenAPI document is unchanged.
- Renamed (decision 0020, sections 5 and 7): `TokenStore` -> `TokenRegistry`, `TriageStore`
  -> `TriageLinks`, `SessionStore` -> `SessionTable`, `ArtifactStore` -> `ArtifactBlobs`,
  `SecretStore` -> `SecretFiles`, `AuditStore` -> `AuditIndex`, `ApprovalStore` ->
  `ApprovalLog`; the S3 mirror's `Mirror` -> `S3Mirror`; OIDC's `Provider` ->
  `IdentityProvider`; the agent's `Lease` -> `AgentSession`; `Grant` -> `AttemptGrant`; `Hold`
  -> `ImageHold`; the MCP server's `Leases` -> `OpenLeases`. "Build agent" is now "worker":
  `remote/buildclient.py`'s `BuildAgent` is `remote/workerclient.py`'s `WorkerClient`, and
  `build_agents` is `connected_workers`; history's `Scope` is `HistoryView`.
- `GET /workers` lists the workers (registrations that take builds, tests or simulations);
  `GET /agents` now lists only those that serve stations or take no jobs. A registration that
  does both is in each.
- Core imports no plug-in: the import-linter contract has no exceptions left, and covers every
  core module (a test checks the list).
- CI checks that core never imports the optional plug-ins (import-linter; decision 0020).
- `fastboot` (flash) and `ppk2` (meter) are marked experimental: neither has run on hardware.
  `hillab lab show` and `lab check` (and their `--json`) list a station's experimental
  drivers, and opening one writes an `experimental` entry to the attempt's action log.
- A test fails if the README or docs name a `hillab` command or a `driver:` that doesn't
  exist.

### Docs

- The specification, README, concept mapping, plan format and adopting pages rewritten to
  match the code: the new identity and stance on upstreams (Labgrid added), "Target" for every
  build system, what is built versus designed for drivers, media, Linux boards, flaky tests,
  known issues and categories, and a README command table that lists every command.
- Criterion 9's review (M6): the API reference names what answers without a token, the body
  cap and optional bodies; security, operating, deploying, remote agents, concept mapping,
  adopting, plan format (variant keys, `secrets`, the `submit` event), record format, Linux
  boards, writing drivers, the bench guide and the demo checklist corrected where they had
  drifted from the code.
- The drift audit (`notes/audits/`), its bench evidence (`notes/evidence/`), decision 0019 and
  the Phase 4 plan.

### Fixed

- Over TCP, request bodies are capped (1 MiB; 5 MiB for `/hooks`) before anything reads them,
  and answered `413` with the API's usual `{"error": "too_large: ..."}`: FastAPI read a whole JSON body before checking the caller's token. The
  station proxy reads at most 1 MiB of a body it refuses. Its artifact uploads keep their own
  cap and are streamed (decision 0027).
- A Linux boot that fails in a pytest test (`dut.boot_to_shell()`) is the lab's, as in ptest:
  the step's code (`login_timeout`, `kernel_panic`, ...) is a station diagnosis, so the job is
  retried on a sibling and counts against the board. It was `test_error`: `broken`, but never
  retried and its step lost.
- A uhubctl port stays off for `off_time` before power returns even when one job switched it
  off and the next switches it on, as within a power cycle: back a second later, an nRF DK's
  J-Link sometimes enumerated as `1366:0101`, with no serial port, and its station was
  quarantined (the fault noted on `nrf52840dk-b` in M6).
- Without Linux's sysfs (macOS), `hillab init`'s template names ports `usb:CHANGE-ME`, the form
  that works there, and says detection didn't run; it named `/dev/serial/by-id/`, which a Mac
  doesn't have (found walking the quickstart as a new macOS user, M6).
- A station still holding `hillab init`'s `CHANGE-ME` placeholders is refused as
  `bad_config` (the test's setup), naming what to fill in, and has nothing to tear down. Running
  before filling in the template tried the board three times as `device_gone` and raised its
  fault rate (found walking the quickstart on a clean Ubuntu machine, M6).
- `hillab run` with a daemon exits `2` for a run that never started (a plan that doesn't
  load), as it does without one; it exited `1`.
- A requalified station's fault rate starts again from zero: it kept the rate from before, so
  one more fault quarantined a board that had just passed every canary cycle (found on the
  bench, M6).
- Two attempts sending the same image to one worker at once both get it: the worker answered
  the second without reading its body, which reset the connection, and the attempt was
  `broken` (found on the bench, M6). A worker that fails a test's attempt now counts against
  the worker's link, not the board it leased: three such failures quarantined a healthy
  ESP32-C3.
- `dut.shell.put` and `get` over SSH work with an IPv6 address (the FRDM-IMX93's recovery link
  is link-local): scp took `fe80` for the host (found on the bench, M6).
- A full table of pending logins or device codes drops the oldest instead of refusing new
  ones: anyone could start a thousand and block every login for ten minutes.
- An attempt's spec leaves out the test's fields that are at their defaults, so an agent a
  version behind on the same protocol still takes it: a dev54 agent refused Yocto QEMU tests
  over an empty `params` and `flaky` it didn't know (found on the bench, M5).
- A response from an agent cut off mid-body (`IncompleteRead`, as when the agent restarts)
  is `agent_unreachable`, the link's fault, instead of escaping as an `engine_error` that broke
  the job without a retry (found on the bench, M5: a pre-lease canary just after the Pi agent
  restarted).
- The "no credentials" messages of `history`, `submit` and `lab lease` said
  `hillab login <url>`; it's `hillab login --url <url>`.
- A canary that failed because its agent was unreachable, or was stopping (a restart's SIGTERM
  kills the flash tool mid-write), counted against the board and could quarantine a healthy
  one. It isn't counted now: the station stays as it was, its next background canary waits
  30 s, and a job doesn't wait for it. Found on the bench: an FRDM-IMX93 quarantined by an
  upgrade restart (Dec 13) and three nRF boards by the protocol-2 cutover (Dec 15).
- `lab requalify --cycles` was ignored when a daemon ran; it ran the configured count.
- `tests/bench/fork_pr_check.py`: a job the coordinator refused when it made the waiting run
  (`broken`, `secret_not_bound`, no attempt) no longer counts as having run before the approval.
- The fork-PR kit's README: the second push adds `tests/escape/push.txt` (new the first time).

## 0.16.1 (Phase 3 M6 tools: audit reconcile, the two-lab soak, the fork-PR kit)

Tools for milestone M6 ([decision 0018](https://github.com/hillab-dev/hillab/blob/main/notes/decisions/0018-second-lab-and-production-prs.md)):
`jigworks audit reconcile`, and bench scripts for the two-lab soak, the lab boundary and a live
fork PR. Runs without a daemon now write the audit log, and a CI job runs the sandbox's
conformance suite in rootless Podman, which found and fixed two bugs below.

* Fixed: two sandboxed jobs starting at once on a worker could fail `sandbox_setup_failed`
  ("No such file or directory" moving the Jigworks wheel), as both wrote it to the same
  temporary file. Each now writes its own. Found by the fork-PR kit's first run in a real
  sandbox in CI.
* Fixed: the sandbox's escape probes took `GPG_KEY`, which Python's official images set to a
  public key's fingerprint, for a leaked secret.
* `jigworks audit reconcile [--since T] [--json]` checks the audit log against the results
  tree: leases against the attempts that held stations, approvals and overrides against runs,
  drains, returns, quarantines and requalifies against stations' histories, and deliveries
  against the secrets attempts got. Files only, so it works on a restored backup; exit 1 on a
  mismatch ([decision 0018](https://github.com/hillab-dev/hillab/blob/main/notes/decisions/0018-second-lab-and-production-prs.md), section 4;
  docs: operating, "The audit log").
* A job's `lease.granted` and `lease.released` events name their attempt (`attempt`).
* `jigworks run` and `jigworks repro` with no daemon, and `jigworks lab requalify` and
  `lab lease` with no daemon, write the home's audit log: their leases, secret deliveries and
  quarantines were not recorded before. A secret is now given to such a run only if its
  delivery can be recorded, as with the daemon.
* The fork-PR kit (decision 0018, section 3): `tests/bench/fork_pr/` adds to a fork of the demo
  repo one test per escape attempt (secrets and tokens, the network, other stations, outliving
  the attempt, changing what runs), at build and test time, each passing only when its attempt
  failed. `tests/bench/fork_pr_check.py` checks the PR's runs from outside: the audit log, the
  records, the PR's status and, with `--host-check`, the worker hosts. CI runs the attempts in
  the sandbox and with a planted hole (docs: bench guide, "Bench drills").
* `deploy/systemd/jigworks-admin` runs a command as the system unit's service user with the
  unit's settings, so an operator can run `status`, `token` or `approve` against a coordinator
  whose home is private to that user (docs: deploying, "Running commands").
* `jigworks enqueue --plan-root DIR` queues a plan directory on this host (no repo), and
  `--only KIND` limits a run to host, emulated or hardware variants. With `jigworks-admin`, this
  is how a local plan reaches a coordinator under the system unit (docs: deploying).
* `jigworks daemon --no-mirror` ignores `store.mirror`: a restored copy must not write into the
  original's bucket. The restore drill uses it (when the image has it) and limits its containers
  (`--limits`, default 2 CPUs and 2 GB each), for a shared host.
* Bench scripts for milestone M6 (decision 0018): `tests/bench/lab_soak.py` runs the 100-run
  soak across two labs (two projects kept waiting at the same class, the daemon's process tree
  sampled, the audit checked) and writes a report for the hand audit; `tests/bench/lab_boundary.py`
  checks that each lab's admin is refused on the other lab and that agents listen on loopback
  only (docs: bench guide, "Two labs").

## 0.16.0 (Phase 3 M5: fair share and the production coordinator)

Phase 3 M5 ([decision 0017](https://github.com/hillab-dev/hillab/blob/main/notes/decisions/0017-fair-share-and-production-store.md)): fair
share between projects, PostgreSQL as the reference store with a mirror to object storage, a
container image, a system unit, health checks, backup and restore, and tests' history and the
stations' timeline. Four independent reviews' findings are fixed (below).

**Upgrading:** the index migrates itself on the daemon's first start; upgrade every machine
that opens the index (CLI, reports) to 0.16.0 too, as 0.15 knows nothing of the new tables.
Fair share is on by default, so
queued work from several projects no longer runs strictly oldest first
(`scheduling.fair_share: false` keeps the old order). A relative `inventory:` in `config.yaml`
is now relative to the home, not the daemon's working directory. To move an index to
PostgreSQL: stop the daemon, set `JIGWORKS_INDEX_URL`, run `jigworks index rebuild`, start it.

### Fair share between projects

* Projects sharing a coordinator take turns. Within a priority class, the project that has used
  a lab's stations least lately gets the next free station, and the project with the fewest
  running runs (then the least station time) gets the next free run slot. A higher class still
  always goes first; nothing is preempted.
* Station time decays with `scheduling.half_life` (default `1h`). `repos[].share` weights a
  project (default 1: `share: 2` gets twice the time). `labs[].own_projects` puts a lab's own
  projects first on its stations, within a class.
* Lease reuse gives way: a station held for a run's next job goes to another project's waiting
  job instead when that job would get it.
* `jigworks status` shows each queued run's project and a share table; `GET /status` has a
  `share` block (filtered for tokens restricted to projects), and queue rows carry `project`. A
  job held back by fair share says why in its run's `waiting` event.
* Usage survives a restart: the daemon rebuilds it from the index's recent attempts.
* `scheduling.fair_share: false` keeps the old order: priority, then oldest first.

### The store

* PostgreSQL 16 is the reference store; SQLite stays the default. The index's URL can come from
  a file (`JIGWORKS_INDEX_URL_FILE`) as well as the environment. On PostgreSQL the daemon keeps
  a pool (`store.pool_size`, `store.max_overflow`) and waits up to `store.connect_wait` (60 s)
  for the database at start, then exits non-zero.
* One coordinator writes to a database at a time: a second daemon with the same PostgreSQL URL
  refuses to start ("another coordinator writes to this database").
* The index's schema is versioned and migrated forward on the first start after an upgrade,
  under a lock; the audit log's and logins' tables are covered too. An index written by a newer
  Jigworks is refused instead of downgraded. Commands that only read a current index no longer
  wait on a busy daemon.
* The index remembers which results tree it belongs to (`results/.store-id`). The daemon and
  other writers refuse another tree's index: rebuild it, or point `JIGWORKS_INDEX_URL`
  elsewhere.
* New `jigworks index rebuild`: rebuilds the index from `results/` and `audit/` with the daemon
  stopped (it refuses while one runs; `report --rebuild-index` now does too, and no longer drops
  tables under a running daemon). Quarantined and drained stations stay so. Runs left queued or
  running are finished as `error` ("lost: ..."), at the rebuild and at the daemon's next start.
  Logins are kept. `--check` compares the index with the records without changing anything (exit
  1 if they differ).
* Records can be mirrored to S3-compatible storage (`store.mirror`): finished runs, each with a
  `MANIFEST.json` of sizes and SHA-256s uploaded last, overrides re-uploaded, station histories
  and the audit log. Secrets, tokens, logins, agents and the configuration never are. `jigworks
  store pull` restores a bucket's runs (each only if its manifest matches) and audit log into a
  home.
* New `jigworks store status` and `GET /store` (admin): backend, schema version, store id, the
  index's counts, and the mirror's runs pending, last success and last error.
* The backup list in the operating guide now comes from one place and includes `secrets/` and
  `auth/` (`pins.json`), which it left out.

### History and the timeline

* `jigworks history` shows tests' results across runs: with no test, a tally of the runs by
  outcome and each test's pass rate, first-try passes, retries, flaky runs and durations
  (emulated runs apart); with a test, its runs newest first with the station of each attempt,
  diagnoses and measurement values. `--failures` lists every job that didn't pass, and `--runs
  FILE` narrows it to a soak's runs: the tally soak scripts used to make from `run.json`.
* `jigworks timeline` shows the stations' use over a window (default 24 hours, at most 7 days):
  each lane's busy and held share, then its states and attempts in time order.
* Both read this machine's index, or a coordinator's API with `--url` (`JIGWORKS_TOKEN` or
  `jigworks login`); `--json` gives the same document either way.
* New routes, all with the `read` scope: `GET /tests` (the summary), `GET
  /tests/{test_id}/history` and `GET /timeline`. Each caller sees its projects' runs, other
  projects' jobs on its labs' stations, and on a station it can see, another project's attempt
  as a `busy` bar with nothing but its times. A test it can see no run of is a 404.
* New MCP tools: `test_history` and `station_timeline`.
* History is grouped by project (the repo's), never by the plan's name: two repos whose plans
  share a name have separate histories. The static report's test pages are split the same way.
* `GET /runs?project=` now takes a project (the repo's), as the new routes do, instead of a
  plan's name.
* The timeline (report, CLI and API) shows when a Linux station was held for its run's next job
  and when its known-good image was being written back, from the new `hold`, `hold_end`,
  `restore` and `known_good` station events, alongside leases, resets, quarantines and drains.

### Deploying, health, backup and restore

* A container image for the coordinator, `ghcr.io/jigworks-dev/jigworks` (amd64 and arm64, tags
  `X.Y.Z`, `X.Y` and `latest`), built by each release from its own wheel: the daemon as uid
  10001, its home a volume at `/var/lib/jigworks`, port 8470, a health check built in. For
  coordinators with `execution.local: false`; agents and workers keep their own installs.
  `deploy/compose.yaml` is an example with PostgreSQL and Caddy.
* A hardened system unit, `deploy/systemd/jigworks.service` (`Type=notify`, its own user, no
  capabilities, a read-only system), and a daily backup timer that keeps the newest archives and
  can encrypt them with `age`.
* The daemon tells systemd when it's ready and when it's stopping (`sd_notify`, no new
  dependency).
* `GET /healthz` and `GET /readyz`, public, with codes only: `starting`, `stopping`, `index`
  (the index didn't answer within 2 s), `audit` (the audit log can't be written). `jigworks
  health [--ready] [--url URL]` exits 0 or 1.
* `jigworks backup [-o FILE|-] [--no-secrets] [--with-artifacts]`: a tar.gz of everything the
  home must keep, taken while the daemon runs, with a manifest of hashes and counts first. The
  index is never in it.
* `jigworks restore FILE [--force]`: into an empty home and index; it checks every file before
  anything moves in, finishes the runs that were queued or running as `error`, rebuilds the
  index, verifies the audit log, compares the counts and records `home.restored` (a new required
  audit event).
* `docs/deploying.md`: the image, the unit, health checks, a `/hooks`-only public proxy,
  backups, restore and the restore drill (`tests/bench/restore_drill.sh`).

### Fixed

* Two runs building the same plan could fail one build with `engine_error` ("Directory not
  empty") when both finished at the same moment. The second build now keeps the first one's
  identical output.

### Fixed (M5 review)

* A job that needs several stations (a multi-node topology) could take its second station
  ahead of a higher-priority job waiting for it, with fair share on or off. It now takes all
  its stations at once, and only when it would get each of them.
* A job that failed on a station kept waiting for it while another matching station could
  still free up, so with fair share it could end another run's lease reuse on a station it
  would never take. A job now waits only on the stations it would take.
* `GET /status`'s `share` showed a lab-restricted token the usage of its projects on every
  lab. It now shows the usage on its labs only, with `usage_s` their total.
* The canary an idle station runs before a job was counted as the job's project's station
  time. Canaries count for no one, as documented.
* Two daemons on one PostgreSQL index could both claim the same queued run. A claim now
  only succeeds on a run still queued; otherwise the next one is picked.
* A station's `agent_back` event (its agent answers again) was in the index only, not in its
  `history.jsonl`, so `jigworks index rebuild` lost it. It is now in both.
* The timeline's project filter (`/timeline?project=`, `jigworks timeline --project`) no longer
  reveals another project's use of your stations: asking for a project you can't read gives
  the same empty answer as a project with no runs, where before it showed that project's busy
  bars, their count and busy time, and which stations it used. The same holds for runs named
  by id.
* History and timeline times with an offset (`--since 2026-12-10T12:00:00+02:00`) are read as
  that instant; they were read as the same wall-clock time in UTC, two hours off.
* The timeline shows a station restoring its known-good image after an ordinary job when the
  restore began before the window; the band was missing.
* A caller scope that names only projects, or only lab stations, no longer sees everything:
  the unnamed half counts as empty.
* The timeline keeps an attempt that started before the window and ran into it (up to a day
  before); it was left out, so a station busy across the window's start looked idle. Bars
  and busy time are clipped to the window.
* The timeline and the test history agree on which of another project's jobs a lab's member
  sees: the job whose final attempt ran on the lab's station, shown whole on every lane, as
  the run pages do. Before, the timeline judged each attempt by its own station. In history,
  such a job's tries on stations the member can't see keep their status and times but not the
  station's name.
* `jigworks history --failures` and `GET /tests?failures=true` list at most the newest 1000
  failures (`failures_truncated` says there were more), and a summary at most 500 tests
  (`truncated`); a long window could make one answer unbounded.
* A soak's long run list (`jigworks history --runs FILE`) no longer fails with "too many SQL
  variables" past about 30,000 runs: the index is asked 500 runs at a time. Over the API a
  request takes at most 1000 `run` ids (a 400 "too many runs: narrow the list" past that),
  and `--url` refuses a longer list, pointing to the coordinator's own index.
* The MCP server's `test_history` tool takes `until`, `lab` and `station`, and
  `station_timeline` takes `station` and `project`, as the API and the CLI do.
* The mirror no longer uploads a run while one of its attempts that had secrets is still
  unredacted, and the daemon starts the mirror only after it has redacted what a stopped daemon
  left behind.
* One run the bucket refuses (a 4xx, a name it won't take) no longer holds up every later run;
  `store status` lists it with the reason. File names that aren't UTF-8 are mirrored.
* Files over 5 GiB, which the mirror can't upload, are listed in the run's manifest, and
  `store pull` reports them per run instead of restoring the run as if whole.
* A run overridden while its re-upload was cut short can still be restored: its new manifest
  goes up first, as `MANIFEST.next.json`.
* The mirror no longer overwrites another results tree's `store-id` in the bucket: it refuses
  the prefix. `store status` and `GET /store` no longer create a store id.
* `store pull` without `--merge` refuses a home that has station histories or an audit log, not
  only runs, and never overwrites a file in the home. A malformed manifest skips its run
  instead of stopping the pull.
* An audit month file name with a trailing newline is no longer taken for one.
* An index rebuild that stopped half way is refused by the daemon and `jigworks run` until
  `jigworks index rebuild` finishes, instead of being adopted with stations back to ready.
  A rebuild skips (and lists) a `run.json` or record it can't read, always clears the audit
  tables, and drops logins of another results tree's index.
* On PostgreSQL the daemon checks its writer lock every 30 seconds (with TCP keepalives on
  its connection) and exits non-zero if it was lost, so systemd restarts it. PgBouncer in
  transaction mode isn't supported.
* Commands that only read the index (`status`, `history`, `report`, `store status`,
  `lab list`, `audit`...) no longer migrate it under a running older daemon: they ask you to
  restart the daemon or rebuild the index.
* A relative `inventory:` in `config.yaml` is relative to the home, for the daemon and for
  backups alike (the daemon used to take it relative to its working directory). An inventory
  that would take in the home itself, the index, a cache or other kept files (`inventory: .`)
  is left out of backups, which say so; `restore --force` never deletes outside the home, and
  an inventory outside it (`../shared/inv.yaml`) is backed up under `external/` and restores.
* `jigworks restore` refuses an archive with any file outside the paths a backup keeps (such
  as an `index.db` or a git hook under `work/`) before anything changes.
* `jigworks restore` checks that nothing in the home is in the way before it empties
  anything, copies files when the home spans file systems, and if putting files in place
  fails midway says "home partially restored" and what failed, instead of a traceback.
* `config.yaml` is owner-only after a restore. `backup --no-secrets` warns when `config.yaml`
  holds a credential itself (a webhook secret, a forge token, a chat webhook URL, a login
  client secret) rather than `env:NAME`.
* `jigworks backup --json` has the archive's `path`, the index's `counts` and
  `counts_before`, and the runs `queued`.
* `/readyz` runs one index probe at a time and reuses its result for a second, so a hung
  database no longer starts a thread per request.
* The backup timer keeps the newest `KEEP` finished archives (`.partial` files no longer
  count; ones a failed run left go after a day) and refuses `KEEP=0`, which deleted the
  archive just taken.
* The deploying guide restores as the service user with the service's environment
  (`systemd-run`), and in a container as the drill does; it and `deploy/compose.yaml` make the
  secret files and `config.yaml` readable by the image's user (uid 10001).
* `deploy/Caddyfile` serves only `/hooks` on the public name; the API is on a private name
  that answers 404 outside the private address ranges.
* The unit's `TimeoutStopSec` and compose's stop grace are 10 minutes: the daemon waits up to
  60 s for each running run in turn.
* The release pushes the image only after PyPI took the wheel, and moves `X.Y` and `latest`
  only forward.
* The restore drill takes its token from a file or the environment and passes the database
  password with `--env-file` (neither on a command line), and checks that drained and
  quarantined stations are still so.

## 0.15.1 (Phase 3 M4 closed: GitHub login checked live)

Logging in through GitHub, in a browser and from the command line, checked on the reference
bench. Two fixes it found, and the docs for HTTPS in front of the coordinator. Upgrade the
coordinator; agents and workers don't serve login.

### Fixed

* Approving a command line's login (`/auth/device`) in a browser was refused as cross-site:
  login pages sent `Referrer-Policy: no-referrer`, under which browsers send `Origin: null`
  with the page's own form. They now send `same-origin` (still no referrer to another site).
* A browser login with no `next` landed on a 404; `/` now says who is logged in.
* Logging in: the docs show HTTPS through any reverse proxy (Caddy and nginx examples);
  Tailscale is one option, never a requirement.

## 0.15.0 (Phase 3 M4: people, roles, secrets and the audit log)

People log in (GitHub or any OIDC provider) and get roles per project and lab; trusted runs get
named secrets, bound to events, refs and workers, and redacted from what they write; the
approvals, overrides, secrets, tokens and logins that matter go to a hash-chained audit log that
fails closed; and `jigworks submit` lets an existing CI job hand HIL work to Jigworks. Two
security reviews' findings are fixed. **Coordinators: adopt your agents and workers after
upgrading** (see Upgrading below), or the coordinator refuses their tokens.

### Identity, roles, secrets and the audit log (Phase 3 M4, decision 0016)

With no `auth:` and no `secrets:` in `config.yaml`, everything works as before: tokens keep
their scopes, labs and projects. The audit log is on by default, so the home gains `audit/`.

* One caller type for every request (`Principal`: the Unix socket's user, a token or a person)
  and one place for every check (`auth/policy.py`): each route declares its action
  (`need("approve")`), and the OpenAPI document names it (`x-jigworks-action`).

**Logging in**

* People log in (decision 0016, section 3): through GitHub (OAuth with PKCE, scopes
  `read:user read:org`) or any OpenID Connect provider (discovery, PKCE, `state` and `nonce`;
  the ID token's issuer, audience, expiry, issue time and nonce are checked). Configure them
  under `auth.providers`; each needs an allow-list (`users`, `orgs`, `teams`, `groups` or
  verified email `domains`), checked at login and again on every request. See "Logging in and
  roles" in the docs.
* `jigworks login --url URL` logs in from any machine, over SSH too: it shows a code, you
  approve it in a browser, and the CLI keeps the session in
  `~/.config/jigworks/credentials.json` (0600). `JIGWORKS_TOKEN` still wins when set.
  `jigworks logout [--all]`, `jigworks whoami` and, for admins, `jigworks session list|revoke`.
* Sessions are opaque (`jwsess_...`); the coordinator keeps only their SHA-256, in a `session`
  table of its database. Browser sessions last 12 hours, 2 hours idle; CLI sessions 12 hours
  (`auth.session`). Logout, `--all` and an admin's revoke take effect on the next request.
* Browser sessions use a `__Host-jw_session` cookie (`Secure`, `HttpOnly`, `SameSite=Lax`).
  Writes with it need the `X-Jigworks-CSRF` header and an `Origin` equal to `auth.public_url`;
  bearer requests are exempt. Redirects come only from `public_url`, and the page to return to
  after login must be a local path.
* New routes, on the TCP listener and only with `auth:` configured: `/auth/login`,
  `/auth/callback/<provider>`, `/auth/logout`, `/auth/session`, `/auth/device`,
  `/auth/device/token` and, for admins, `/auth/sessions`. Every answer is `no-store`.
* Config checks: a provider without an allow-list, an `http://` public URL (other than
  loopback), `auth` without `api.listen`, two providers with one name, or an `oidc` provider
  without `issuer` are refused.
* Logins, failed logins (with a reason), logouts and device approvals go to the audit log;
  revoking a session is a required event, so it fails closed. No session, code or state is
  ever logged or audited.

**Roles**

* People who log in get roles from config (decision 0016, section 4): `viewer`, `developer` and
  `maintainer` per repo (`repos[].roles`), `lab-admin` per lab (`labs[].admins`), and admins
  (`auth.admins`). Subjects are logins, teams, groups or immutable ids (`github:id/583231`);
  `"*"` is any person who may log in, as a viewer. Roles add up; with login configured, a person
  who matches nothing may do nothing, reads included. Tokens and the Unix socket work as before.
* Login and team names are pinned to the provider's immutable ids on first match
  (`<home>/auth/pins.json`, 0600): a renamed or reused name gets no role, and the audit log
  says so (`auth.pin_mismatch`).
* Who may approve an untrusted commit and override a run is per repo (`repos[].policy`):
  maintainers by default, lab admins as an option. A PR's author can't approve its own commit
  unless `self_approve: true` (admins and the Unix socket excepted). A `/jigworks approve`
  comment counts only when maintainers may approve, and never from the PR's author. Refusals
  are in the audit log; approvals and overrides record `by_id`, the approver's stable id.
* Every route's check goes through one place, `auth/policy.py`, and a test fails if a new route
  declares no action or lets a person reach another project's run, job, station or lease.
* Config checks name their place (`repos[2].roles.maintainer[1]`): malformed subjects, unknown
  providers, `"*"` outside viewer, roles without `auth:`, and two repos with the same project
  name when login is configured.

**Secrets**

* Secrets for trusted runs (decision 0016, section 5): a build or test names the secrets it needs
  (`secrets: [NAME]`); `config.yaml`'s `secrets:` defines them (value from `env:NAME` or a 0600
  file; a literal value, a file others can read, empty `projects` or `refs` and a name defined
  twice for a project are config errors) and binds each to projects, refs, events, job kinds and
  workers. Only trusted runs of a configured repo get one: never untrusted, approved or
  local-directory runs, never a sandbox. For `manual` and `submit` runs the ref counts only if
  the coordinator's mirror has the commit on it; for `pr` runs the base branch counts, and only
  same-repo PRs. A refused secret makes the job `broken` (`secret_unknown`, `secret_not_bound`
  naming the failed condition, `secret_missing`, `secrets_refused`, `audit_unavailable`),
  decided when the run is prepared and again for each attempt.
* Values are read for each attempt, so a new one applies to the next retry. `as: env` puts it in
  the attempt's environment; `as: file` in a 0400 file in a fresh 0700 directory
  (`JIGWORKS_SECRETS_DIR`), wiped when the attempt ends. Containers get `-e NAME` and the files
  read-only at `/run/jigworks/secrets`. Attempt processes with secrets get a core-dump limit of
  0. Records list the names they got (`environment.secrets`).
* Workers: a job with secrets goes only to a worker that registered with `secrets: true` and
  that the secret's `workers` allow. A worker doesn't take secrets with `--untrusted-only`, a
  sandbox for trusted runs, or the new `--no-secrets`. Values travel in the job body's own
  `secrets` field; the worker refuses them (`409 secrets_refused`) for an untrusted or
  sandboxed job, and takes them out of the body before storing the job, so they never reach
  `attempt-spec.json`, its job list or a traceback.
* Redaction: each value, its base64 (standard and URL-safe, every alignment), percent-encoded and
  JSON-escaped forms and each 8+-byte line of a multi-line value become `***NAME***` in
  attachments and records, on the worker and again on the coordinator, and in the run's live
  events; Jigworks' `jwt_` and `jwsess_` secrets too. Artifacts are scanned, never changed: a
  match adds a `secret_in_artifact` note.
* `jigworks secret list|set|rm` (`set` reads stdin or `--from-file`, never an argument) and
  `GET /secrets`, `PUT` and `DELETE /secrets/{project}/{name}`, over the store in
  `<home>/secrets/<project>/` (0700/0600). No route returns a value; config secrets are
  read-only there (409).
* Audit: `secret.delivered` for each attempt (required: no record, no value), `secret.set` and
  `secret.removed` (required), `secret.refused` and `secret.redacted` (best effort). No event
  holds a value or a hash of one.
* The variables `secrets:` and login providers read with `env:NAME` never reach a run's
  environment, as the daemon's other secrets don't.
* New page: [Secrets for trusted runs](secrets.md).

**The audit log**

* The audit log (decision 0016, section 6): who did what, in `<home>/audit/audit-YYYY-MM.jsonl`
  (directory 0700, files 0600), one JSON event per line. On by default (`audit:` in
  `config.yaml`: `enabled`, `keep_days`, `rate_limit`).
* Recorded: approvals and overrides, drains and returns, tokens created and revoked (these are
  required), and, best effort, leases granted and released, runs started by a person or CI,
  untrusted runs' held jobs, stations added, quarantined and requalified, config changes and
  the daemon's starts.
* Required events fail closed: if one can't be written, the action isn't taken and the API
  answers 503 `audit_unavailable`. A token whose creation can't be recorded is removed again.
  A revocation goes ahead (it only takes access away) but the command exits 1 and says so.
* A hash chain: each line carries the SHA-256 of the one before. The daemon checks the log's
  end at start and records `audit.chain_broken` if it was cut or changed;
  `jigworks audit verify` walks all of it and exits 1 where it breaks.
* `jigworks audit` lists events (`--since 7d`, `--kind 'station.*'`, `--actor`, `--run`,
  `--station`, `--lab`, `--project`, `--outcome`, `--limit`), as a table, `--json` or
  `--jsonl`; it reads the home directly when no daemon runs. `GET /audit` takes the same
  filters plus `after=<id>` paging, and needs the `admin` scope.
* Best-effort events are rate-limited per kind and actor (20 a minute by default); the excess
  becomes one `audit.suppressed` event. Months older than `audit.keep_days` (400) are deleted,
  and that's recorded. `/status` has an `audit` entry: the directory's size, drops and
  suppressions.
* The index has an `audit` table, refilled from the files, so rebuilding the index loses
  nothing.

**From another CI**

* `jigworks submit` hands a run to a coordinator from another CI job and waits for it (decision
  0016, section 7). It takes the repo, ref and commit from a GitHub Actions job's environment,
  or from the git checkout it runs in, streams the run's progress and exits with the gate's
  result: 0 passed, 1 failed, 2 broken, incomplete or a usage error, 3 timed out or the
  coordinator unreachable. It authenticates with `JIGWORKS_TOKEN` (scopes `submit` and `read`)
  or a `jigworks login` session. `--json` prints `jigworks.cli.submit/1`.
* `POST /submit` starts such a run. The coordinator sets its event, trigger and trust; the body
  can't name them. Refs and commits that look like git options are refused.
* New page "Running hardware tests from another CI", and a GitHub Actions workflow in
  `examples/ci/`.

**Security review fixes**

Five independent reviews of the above, before release, found these; each fix has a regression
test.

* `POST /runs` over TCP no longer lets the caller choose the event: it is always `manual`, and
  any other value is refused with 422. Before this, a `submit` token could send `event: push`
  with a main ref and a feature-branch commit, and get a secret bound to `refs/heads/main`. The
  Unix socket still takes the caller's event.
* `POST /runs` now checks `ref` and `commit` against the same patterns as `POST /submit`. The
  two routes share one definition, so neither value can look like a git option or be a symbolic
  name.
* `POST /submit` now needs the `submit` action in the project: a developer, or a token for that
  project. A viewer of a project could start runs of it before.
* A request whose `Authorization` header is present but empty, or not `Bearer <credential>`, now
  gets 401. It no longer falls through to the session cookie, which skipped the cookie's CSRF
  check.
* A refused drain, undrain or requalify (a station in a lab the caller may not operate) is now
  audited as `station.drained`, `station.returned` or `station.requalified` with `outcome:
  refused` and the reason. The refusal stands even if the audit log is down.
* The OpenAPI document now names the scope and action (`x-jigworks-scope`, `x-jigworks-action`)
  of the routes added through `include_router` too: `/submit`, `/audit`, `/secrets/*` and
  `/auth/sessions*`.
* `POST /approvals` takes an optional `repo`: the repo the commit waits in.
* The API passes the caller to the daemon for a TCP repro, so the audit names the caller and not
  a local user. It also passes the caller for agent registration, so a worker's name can be tied
  to its token.
* `jigworks submit` no longer sends its `Authorization` header when it follows a redirect. The
  daemon client never followed redirects; it now reports one as an error.
* The CLI refuses to send a login session (`jwsess_`) over plain http to another machine and
  asks for the https URL. It prints a warning on stderr when it sends a token that way.
* A secret's `refs` now count, for every event but `pr`, only if the coordinator's own mirror
  has the run's commit on the ref. A client of `POST /runs` naming `event: push` on main with a
  feature commit gets `secret_not_bound` (it used to get main's secrets).
* A run whose plan a local client names with `plan_root` is a local directory's run for secrets,
  whatever `repo` it gives: it gets none.
* An attempt's files are never served unredacted: its `record.json`, which `GET
  /jobs/{id}/attachments` waits for, is written only after the redaction pass, and the test
  process writes its own record outside the attempt's directory until then. Station teardown's
  console captures of a worker's attempt are redacted too.
* After a daemon dies mid-attempt, its next start redacts the attempts it left with secrets (or
  removes their files if a value can't be read) before serving or rerunning anything, and
  removes dead processes' `jw-secrets-*` directories (now named `jw-secrets-<pid>-*`).
* `ptest`/`oeqa` tests that run where their build ran get secrets only if that worker takes them
  (they wait for it, or are `secret_not_bound`), and their job body says the run is trusted (a
  worker refused them before).
* A Yocto build's `last-build.log`, kept in its work dir for the next build, is redacted for
  builds with secrets.
* A worker names what its redaction pass found in the job's result
  (`environment.secrets_redacted`, taken off before the record is kept); the coordinator records
  `secret.redacted` with `where: worker`.
* `PUT`/`DELETE /secrets/{project}/{name}` refused for the project (403) is audited as
  `secret.set`/`secret.removed` with `outcome: refused` (best effort).
* A `/jigworks approve <sha>` comment on one repo's pull request no longer approves another
  repo's run of the same commit: approvals now filter by repo. `jigworks approve` (and `POST
  /approvals`) refuses a commit waiting in more than one repo unless `--repo` names one.
* An agent's name belongs to the token that first registered it: registering the same name with
  another token is refused (409), across restarts (`<home>/agents/<name>.owner.json`). An agent
  whose token is restricted (decision 0014) takes only jobs, and secrets, of the projects the
  token may act for, or the projects its labs allow (decision 0015).
* The daemon resolves a run's commit to one full SHA before deciding its trust, and checks out,
  records and requests that SHA (a symbolic or short commit can't move in between).
* `jigworks repro` over TCP is audited as the caller, never as the client's `requested_by`, and
  refuses a run whose repo isn't configured. Over the Unix socket a local directory's run can
  still be reproduced, without secrets: a run of a repo that isn't configured never gets any.
* A PR comment's approval is recorded by the comment author's immutable forge id.
* A refused override (a code or test failure, no reason) is in the audit log with `outcome:
  refused` and the reasons.
* The config refuses two repos with the same project name whether or not `auth:` is set, and two
  `labs:` entries with the same id.
* Only a browser (web) session can approve a `jigworks login` device code, on the page and in
  the form POST. The new command-line session ends no later than the approving session and keeps
  its login time, so it can't extend a login or reset `auth.fresh`.
* OpenID Connect: an unverified email is never used as a person's login. An `allow.users` entry
  with an `@` matches only an email the provider says is verified; for GitHub providers such
  entries are a config error.
* An `Authorization: Bearer` header with nothing after it is a 401 on the `/auth/` routes, and
  never exempts a cookie request from the CSRF check (`SessionStore.check_csrf` takes
  `via_bearer`).
* A provider's `issuer`, and GitHub's `web` and `api`, must be `https://` (loopback excepted);
  login refuses a discovered `token_endpoint` or `userinfo_endpoint` that isn't https.
* Allow-list names (users; GitHub orgs and teams) are pinned to the provider's immutable ids in
  `<home>/auth/pins.json`, as role subjects are: a name that a rename hands to someone else no
  longer lets them in (`auth.pin_mismatch` in the audit log).
* Role subjects of the form `<provider>:<login>` for an OIDC provider are a config error
  (`preferred_username` isn't stable): use `<provider>:id/<sub>` or a group.
* `forge_actor(provider, login, author_id=...)`: with the forge's id, the actor id is
  `forge:<provider>:id/<author_id>`.
* Session revocation (`DELETE /auth/sessions/{id}`, `logout?all=1`) goes ahead when the audit
  log can't be written, answering 503 with an error saying it isn't recorded (as `jigworks token
  revoke`), and logs a warning.
* The daemon's index database (`index.db`, and its `-wal`, `-shm` and `-journal` files) is now
  created owner-only (0600), and existing ones are made so when opened: it holds a copy of every
  audit line.
* Refused attempts at required audit kinds (`outcome: refused` or `error`) are rate-limited per
  actor like best-effort events and are no longer fsynced; only a successful required event is
  never dropped. A flood of refusals can no longer fill the disk.
* System-actor audit events (failed logins before anyone is known, webhook runs) are
  rate-limited per originator (`client_addr`, `run`, `job` or `station` in their details), so
  one client can't suppress another's events; a kind's system events also have an overall budget
  (ten times the per-key limit). `audit.suppressed` entries now carry the originator and the
  first suppressed event's key fields (`first`).
* A month file that ends in a line cut short by a crash is cut back to its last newline before
  the next append, recorded as `audit.chain_broken` (offset, length and hash of the fragment).
  Previously the next event was glued onto the fragment and lost, even a required one.
* The config digest in `audit.started` and `config.changed` no longer covers secret-bearing
  values (`webhook_secret`, forge and notify `token`, providers' `client_secret`,
  `secrets[].value`, `notify[].url`): literal values are replaced before hashing, `env:NAME`
  references are kept. The first start after upgrading records one `config.changed`.
* An agent's tunnel belongs to the same token as its name: no other token may open it, and a
  registration through a tunnel needs the tunnel to have been opened with the registering token.
* `jigworks secret set` and `rm` say "not done" (exit 1), without a traceback, when the audit log
  can't be written.

**Second review**

Fresh reviewers checked the fixes above; these closed what they found.

* An agent or worker name the coordinator already knows (its stations' inventory files, its host
  profile, a registration, including one over the Unix socket) but that no token owns is now
  refused to every token's registration and tunnel, instead of going to the first token that
  asks. New `jigworks agent adopt NAME --token TOKEN` binds such a name to a token (its id or
  name, as `jigworks token list` shows), and `jigworks agent disown NAME` unbinds one. Both run
  on the coordinator only (the Unix socket, or the home itself when no daemon runs) and are
  audited (`agent.adopted`, `agent.disowned`, required). A brand-new name is still owned by the
  first token that registers it, now from before anything about it is written.
* A worker whose token has `labs` takes tests only on stations of those labs; a worker with any
  restricted token (`labs` or `projects`) no longer takes a run from a local directory. Builds
  and simulations still go by the projects its labs allow (decision 0015, section 1).
* A worker (or agent that runs jobs) removes, when it starts, the attempt directories a killed
  run of it left without a record (their output was never redacted) and its dead processes'
  `jw-secrets-*` directories.
* A secret's `refs` must be full refs (`refs/heads/...` or `refs/tags/...`, globs after the
  prefix): a short one (`main`) is a config error and `jigworks secret set` refuses it, since it
  matched a tag named `main` as well as the branch. A run's short ref is now one full ref (a
  branch; a tag for `tag` runs), never both.
* `jigworks login` refuses a `--url` that is plain `http://` to another machine before it sends
  anything: the device flow's answer carries the session (https, or a loopback address).
* An OpenID Connect provider's `allow.users` lists verified emails or `id/<sub>` (the provider's
  subject, matched exactly). A bare name is a config error, and never matches an OIDC login:
  `preferred_username` is often the person's own to set, so someone else could take a listed
  name before its owner first logged in. **Upgrade note:** replace bare names in an OIDC
  provider's `allow.users` with the person's email or `id/<sub>`, or the config is refused.
  GitHub logins are unchanged.
* Refused attempts at audited actions are in the audit log (`outcome: refused`, best effort,
  rate-limited): a token or person refused by a route's coarse check (401 or 403: no scope, no
  role anywhere, no recent login) at approve, override, drain, undrain, requalify, session
  revoke and secret set/remove, with the run, station (and its lab), session or secret, and the
  client's address; and the override route's own check of a token's project.
* Audit log: if appending fails right after a line cut short by a crash was cut off, the cut-off
  fragment is put back, so the next append still records it as `audit.chain_broken` (with its
  size and hash) instead of losing it without a trace.
* Audit log: events by the system actor with no client address, run, job or station detail
  (`run.untrusted_refused`, a revoked `lease.released`) are rate-limited per subject (the run,
  the lease), so one run's or lease's events can't use up the others' budget. docs/security.md
  says how to make the client address the real client's behind a reverse proxy on another host
  (`FORWARDED_ALLOW_IPS`).
* Audit log: the config digest in `audit.started` replaces each literal secret with its
  HMAC-SHA256 under a key private to the daemon (`<home>/audit/digest.key`, 0600, made at first
  start), so swapping one literal secret for another is a `config.changed`, and the digest can't
  be used to test guesses. With literal secrets in `config.yaml`, the first start after
  upgrading records one `config.changed`.
* Audit log: approval and override events, allowed and refused, carry the run's labs (an
  approval: the labs that allow the project; an override: the labs its failed jobs ran in). One
  event per decision: `lab` is the first, and a `labs` detail lists them all when there are
  several; a lab-admin of any of them reads it (`GET /audit`, `--lab`).
* A worker killed after an attempt with secrets wrote its record but before the redaction pass
  also has that attempt removed at its next start.

### Fixed

* A firmware that hangs on a station behind an agent is confirmed a hang again
  (`hang_confirmed`), not failed at once with `expect_timeout`: output that left the board
  before the test's command but reached the coordinator after it (a late boot banner) no longer
  counts as an answer. Silence after a command is judged on the agent's clock.
* With `execution.local: false`, a test attempt no worker takes (the worker went away, or its
  token serves only other labs) is `broken` with `no_worker`, never run on the coordinator.
* `jigworks override` without a daemon names the override's labs from the inventory, as the
  daemon does.

**Upgrading** (from 0.14 or earlier, coordinators):

* Agents and workers registered before this release have no owner, so the coordinator refuses
  their tokens until you run, on the coordinator, `jigworks agent adopt <name> --token <its
  token>` for each one (`jigworks status` lists them).
* Secrets bound to short refs (`refs: [main]`) must become full refs (`refs/heads/main`), and
  bare names in an OIDC provider's `allow.users` must become verified emails or `id/<sub>`, or
  the config is refused.
* With literal secrets in `config.yaml`, the first start records one `config.changed`.

## 0.14.2 (Phase 3 M3 closed: every part of the sandbox, on Podman, for Zephyr, ESP-IDF and Yocto)

Untrusted runs now do everything a trusted one does, in the sandbox: prepare the environments
they need, build Zephyr, ESP-IDF and Yocto, and test on lab stations. The sandbox is an
interface with a conformance suite, so other backends can follow. Upgrade workers that take
untrusted runs: a worker's Yocto builds ignored trust before this release.

* Untrusted Yocto builds run in the sandbox (decision 0015): kas and `bitbake --runall=fetch`
  through the egress proxy, then the build with no network, as the worker's own user (Podman's
  keep-id). Their own work dir (`<work>/untrusted/yocto/`, pruned after 3 days) and caches
  (`cache/yocto-untrusted/`); the trusted downloads and sstate are read-only mirrors
  (`sandbox.yocto_mirrors`). Before, they were `broken` (`sandbox_unsupported`).
* Security: a worker's Yocto builds took a path of their own that ignored trust; an untrusted
  one on a sandboxed worker offering `--builds yocto` would have run outside the sandbox. It
  now runs in it, and is refused on a worker without one.
* The egress forwarder inside a sandbox is a small program of its own, run by the image's
  python3: images without Jigworks (the kas image) reach the proxy too.
* Untrusted runs prepare the environments they need (decision 0015, section 6): a new west
  manifest or Zephyr version, an ESP-IDF release. Each command runs in a sandbox whose only way
  out is the worker's egress proxy (`remote/egress.py`): HTTPS to public addresses only, never
  loopback, the LAN, Tailscale or the coordinator, each connection logged in the environment's
  build log. They go to the worker's `envs-untrusted/` and `toolchains-untrusted/`, which
  trusted runs never use; untrusted runs use trusted environments read-only. Before, such a
  run failed with `environment_needs_trust`.
* Sandbox backends (decision 0015, section 6): the sandbox is an interface (`check`, `prepare`,
  `command`, `register`, `describe`) with a written contract, and the escape tests are its
  conformance suite (`JIGWORKS_TEST_SANDBOX`). `--sandbox podman` and `docker` are its `oci`
  backend; `sandbox.runtime` picks the engine's OCI runtime (`runsc` for gVisor, `kata`).
  Records say `environment.sandbox.backend`.
* `sandbox.images`: a sandboxed worker's image per build system (`esp-idf: docker.io/espressif/idf:...`),
  before `default_image`. The sandbox keeps the image's entrypoint, as trusted container builds do.
* Fix: an ESP-IDF build in a container no longer needs ESP-IDF on the host (a sandboxed worker
  has none; the image has it). Untrusted ESP-IDF builds now run in the sandbox.

## 0.14.1 (security fixes for untrusted source; the coordinator runs no build tools)

Found during M3's bench checks: two ways an untrusted commit's source reached past the sandbox,
and build tools the coordinator still ran with `execution.local: false`. Upgrade coordinators
and workers that take untrusted runs.

* Security: the source sent to a worker or build agent no longer follows symlinks. A link
  inside the tree goes as a link; one leading out of it is left out. Before, a commit could link
  to a file of the coordinator's (`tokens.json`, `secrets.env`) and have its content packed into
  the source, which an untrusted build's sandbox then received.
* Security: untrusted source never chooses the west workspace. A commit carrying a
  `.west/config` made a worker resolve, and run `west manifest --freeze` on, the commit's own
  "workspace", outside the sandbox; the workspace is now the worker's own (`$ZEPHYR_BASE`'s).
* With `execution.local: false` the daemon runs no build tools at all (criterion 3 of the
  Phase 3 plan): preparing a run it no longer runs `west`, `cmake` and the other tools'
  `--version`, `west topdir` in the checkout or `west manifest --freeze`. A run's provenance
  then holds no tool versions of its own; each build record has those of the worker that built
  it, as before.
* `examples/ble-link`: the write central connects only to its peripheral (by its advertised
  name, which the peripheral now puts in its advertisement too). On the bench a neighbour's BLE
  device appeared and the central connected to it instead.

## 0.14.0 (Phase 3 M2 and M3: labs as boundaries, workers and the sandbox)

Labs bound who may use which stations ([decision 0014](https://github.com/hillab-dev/hillab/blob/main/notes/decisions/0014-labs.md)),
and untrusted code (fork PRs, approved commits) runs only in a sandbox on a worker
([decision 0015](https://github.com/hillab-dev/hillab/blob/main/notes/decisions/0015-workers-and-sandbox.md)).
On the reference bench a rootless Podman worker on the coordinator's host built and tested
approved commits on the pi's and the Beelink's boards, through the station proxy, with escape
probes in the builds and the tests finding no secrets, no network and nothing writable outside
their build directories. Still to come in M3: preparing environments in a networked sandbox,
and sandboxed untrusted Yocto and ESP-IDF builds.

* Labs as boundaries, part 1 (Phase 3 M2, [decision 0014](https://github.com/hillab-dev/hillab/blob/main/notes/decisions/0014-labs.md)):
  `labs:` in the coordinator's config gives each lab the projects it allows (`projects: [...]`,
  default `public`) and labels for all its stations (`labels: { region: eu }`). A project is a
  `repos:` entry's `name` (else its URL's last part), never the plan's `name`. A job only goes
  to stations in labs that allow its project, and says so when none does; a run of a local
  directory may use every lab. `requires` may name a lab (`lab: guest-bench`) or a lab label,
  and `jigworks check` knows the labels. A multi-node job's stations come from one lab.
* Labs as boundaries, part 2: tokens restricted to labs and projects
  (`jigworks token create NAME -s lab --lab guest-bench`, `--project demo`). A lab-restricted
  token drains, undrains, requalifies, leases and repros only its labs' stations, an agent token
  registers stations only in its labs, and reads show only its labs' stations, leases and agents
  and, of other projects' runs, only the jobs that ran on its stations (consoles included). A
  project-restricted token starts, overrides, approves and sees only its projects' runs. A
  token restricted to labs acts for no project unless it names some. Unrestricted tokens work
  as before. [Operating guide](https://jigworks-dev.github.io/jigworks/operating/#labs-and-who-may-use-them).
* Workers and the sandbox, part 1 (Phase 3 M3, [decision 0015](https://github.com/hillab-dev/hillab/blob/main/notes/decisions/0015-workers-and-sandbox.md)):
  with a daemon, test code reaches an agent's stations through the daemon's station proxy
  (`/attempts/{id}/stations/{station}/...`, over its Unix socket) with a token for its attempt's
  stations only, instead of the agent's key. A call for any other station is refused
  (`not_leased`, noted in the attempt's `station-proxy.log`), and the token is revoked when the
  attempt ends, before station teardown, closing its console streams. `jigworks run` without a
  daemon, and stations on the coordinator's own host, work as before.
* Workers and the sandbox, part 2: `jigworks worker --coordinator URL` runs test attempts
  (`--runs tests`: test code for lab stations, which it reaches through the coordinator's
  station proxy) and simulations (`--runs sims`) for the coordinator; `jigworks agent --runs`
  does the same on a bench host. The coordinator sends the source and images by hash and keeps
  station teardown; records say `environment.worker`. `execution.local: false` in the
  coordinator's config makes a job wait for a worker instead of running in the daemon, and
  `broken` (`no_worker`) after `execution.wait`. [Workers](https://jigworks-dev.github.io/jigworks/remote-agent/#workers-decision-0015).
* Workers and the sandbox, part 3: workers build too. `--builds` takes `zephyr`, `esp-idf` and
  `command` (a plan's own build command) besides `yocto`. A worker resolves and checks the
  build's environment itself, as the daemon does, and sends its lock back for the run's
  provenance; a repro sends the lock to rebuild against. With `execution.local: false` the
  daemon resolves no environment at all. A worker's concurrent jobs no longer race to unpack
  the same source.
* Workers and the sandbox, part 4: `jigworks worker --sandbox podman` (or rootless `docker`)
  runs each untrusted attempt (fork PRs, approved commits) in a container of its own: no
  network, no capabilities, a read-only root, no secrets or home, CPU, memory and process
  limits (`sandbox:` in the worker's config), the worker's own Jigworks installed in a derived
  image. Its only way out is a socket the worker relays to the coordinator's station proxy for
  that attempt, which adds the token itself. **Untrusted and approved runs' tests now run only
  on sandboxed workers**: without one they wait, then are `broken` (`no_worker`), and their
  boards must be behind an agent. A sandboxed record's station diagnoses count against a board
  only if the coordinator saw the error. Every run (and every worker job) loses
  `JIGWORKS_AGENT_TOKEN`. Untrusted builds aren't sandboxed yet.
* Workers and the sandbox, part 5: **untrusted builds run in the sandbox** on a worker that offers
  their system, never on the coordinator: the build's runtime image (or `sandbox.default_image`),
  no network, source and workspace read-only, the build directory the only writable mount. An
  untrusted run uses only environments a trusted run already prepared
  (`environment_needs_trust` otherwise); an untrusted Yocto build is `broken`
  (`sandbox_unsupported`) until approved. `sandbox.registries` applies to build images too.
* `jigworks worker --sandbox podman --untrusted-only`: a worker that takes only untrusted runs'
  jobs, so a bench can add a sandbox without moving its trusted builds and tests.
* Fixed: the coordinator's registration endpoint dropped a worker's `runs`, `sandbox` and
  `untrusted_only`, so workers registered over the API took no tests or simulations and no
  untrusted work. Found on the bench.
* Fixed: with Podman, a derived runtime image (a build's Python requirements, a sandbox's
  Jigworks) was reported as not built: `podman image inspect` gives the bare image id, Docker
  `sha256:<id>`. Found on the bench, with the first Podman sandbox.
* Fixed: a sandboxed Zephyr build failed in a workspace no trusted build had used yet: west
  writes `zephyr.base` to `.west/config` on its first build there, and the sandbox mounts the
  workspace read-only. The sandbox now tells west where Zephyr is (`west -z`).
* Fixed: a sandboxed Zephyr build didn't find the Zephyr SDK: the sandbox's `HOME` is an empty
  tmpfs, which hid the derived image's CMake registration of the SDK. `HOME` now starts as a
  copy of the image's, with a `~/.cache` (without one Zephyr caches in `ZEPHYR_BASE`, which
  the sandbox mounts read-only).
* The artifact store gives each writer its own temporary file: a worker's concurrent attempts
  importing the same build no longer collide.

## 0.13.0 (Phase 3 M1: agents dial out)

The first Phase 3 milestone ([plan](https://github.com/hillab-dev/hillab/blob/main/notes/plans/phase3_plan.md)): bench
hosts need no inbound port. On the reference bench all four agents dial out, and the Beelink runs
as a second lab from an isolated guest network, reaching only the coordinator's API.

* Agents dial out (Phase 3 M1, decision D39 in the [Phase 3 plan](https://github.com/hillab-dev/hillab/blob/main/notes/plans/phase3_plan.md)):
  `jigworks agent --coordinator URL` without `--advertise` keeps one WebSocket open to the
  coordinator (`/agents/<name>/tunnel`, scope `agent`) and serves its API on its own localhost
  (`127.0.0.1:8790`); the coordinator reaches it through the tunnel at a port on the
  coordinator's localhost. A bench host needs no inbound port and can sit behind NAT. The
  messages are unchanged (HTTP per driver call, a WebSocket per console). Both ends ping every
  5 s, so a stalled link closes within ~15 s and the agent reconnects to the same address.
  `jigworks status` shows such an agent as `tunnel`. `--advertise` keeps the old way working.
  CI runs the remote suite both ways.
* An ESP-IDF toolchain installed while the daemon runs (`install.sh esp32s3` on a machine set
  up for the C3) is used at the next build. The daemon read ESP-IDF's environment once and
  kept it, so builds for the new chip failed with no compiler until it restarted.
* macOS bench hosts: a serial console opened right after its board is powered on retries for up
  to 10 s when the open fails with "Resource busy", "Invalid argument" or "Device not
  configured", or finds no port for a moment. macOS keeps a USB-serial device listed while its hub port is off and until the board re-enumerates, and the console
  opened that stale device (the reference bench's ESP32-S3: three `broken` attempts, then
  quarantine). Likely the "serial port busy" seen once during the FRDM drills' requalify too.

## 0.12.2 (Phase 2b closed: lease reuse, the gate)

Lease reuse, the last piece of Phase 2b, and its gate review: every criterion met on the
reference bench and in CI ([decision 0013](https://github.com/hillab-dev/hillab/blob/main/notes/decisions/0013-phase2b-review.md)).

* Lease reuse (D33, [decision 0012](https://github.com/hillab-dev/hillab/blob/main/notes/decisions/0012-linux-stations.md)
  section 7): `share_lease: true` on a test. On a Linux station, when such a job passes, the
  station stays the run's for its next job that shares too and tests the same build; that one
  boots the image already on the board instead of writing it, and the known-good image goes
  back only after the last. Never for untrusted (or approved fork) runs, nor MCU stations. Each
  job's summary in the run record counts `image_writes` and `known_good_writes` (criterion 7);
  board attempts measure `image_writes` in their boot phase. The Yocto example's FRDM tests
  share. `jigworks check` warns about `share_lease` only on a test without a lab variant.
* A job that hits an engine error mid-run releases its station (`suspect`: no teardown ran)
  instead of keeping it, which hung the run's other jobs waiting for it.
* Phase 2b's gate review, [decision 0013](https://github.com/hillab-dev/hillab/blob/main/notes/decisions/0013-phase2b-review.md): Phase 2b closed: every criterion met on the reference bench and in CI, with what the gate doesn't prove and the inspiration review for Phase 3.
* Docs: two guides, [Simulation and multi-node tests](https://jigworks-dev.github.io/jigworks/simulation/)
  (topologies, native_sim and its networks, BabbleSim, the same test on boards, seeds and
  replay, cleanup) and [Yocto images and Linux boards](https://jigworks-dev.github.io/jigworks/linux-boards/)
  (kas builds, ptest and oeqa in QEMU and on a board, Linux stations, lease reuse, the bench
  host).
* Bench guide: a Linux board's USB network link on a `systemd-networkd` host. Without two
  small files, networkd deleted Tailscale's routing rules on every board boot, cutting the
  agent off from its coordinator for ~15 s (found on the Beelink).

## 0.12.1 (M6 step 5: the bench drills)

The FRDM-IMX93's power and link drills ([decision 0012](https://github.com/hillab-dev/hillab/blob/main/notes/decisions/0012-linux-stations.md),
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

### Linux stations: write, boot and test a Linux board ([decision 0012](https://github.com/hillab-dev/hillab/blob/main/notes/decisions/0012-linux-stations.md), M6)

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

### Yocto: builds, QEMU, ptest, oeqa and build agents ([decision 0011](https://github.com/hillab-dev/hillab/blob/main/notes/decisions/0011-yocto.md), M5)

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

### Tool placement ([decision 0009](https://github.com/hillab-dev/hillab/blob/main/notes/decisions/0009-tool-placement.md), M4c)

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

### Environments in containers and a shared git store ([decision 0010](https://github.com/hillab-dev/hillab/blob/main/notes/decisions/0010-environments.md), M4d step 4)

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

### Runtimes ([decision 0008](https://github.com/hillab-dev/hillab/blob/main/notes/decisions/0008-runtimes.md), M4b)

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

### Environments ([decision 0010](https://github.com/hillab-dev/hillab/blob/main/notes/decisions/0010-environments.md), M4d)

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
  ([decision 0005](https://github.com/hillab-dev/hillab/blob/main/notes/decisions/0005-phase2a-gate-without-outside-teams.md)): a
  clean-environment install rehearsal and a 100-run soak across both bench agents take their
  place.
* Phase 2a closed: the gate review is
  [decision 0006](https://github.com/hillab-dev/hillab/blob/main/notes/decisions/0006-phase2a-review.md).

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
the reference bench ([decision 0003](https://github.com/hillab-dev/hillab/blob/main/notes/decisions/0003-phase1-review.md)).
