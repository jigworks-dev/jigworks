# Jigworks

Purpose-built CI/CD for embedded software, starting with Zephyr RTOS. One small Python package
builds your firmware, tests it on the host, in QEMU and on real boards, records measurements and
diagnoses, and tells you whether a failure is **your code** (`failed`) or **the lab** (`broken`).

* **One plan, any context.** `jigworks.yaml` lives in your repo and runs the same on a laptop,
  a single bench or (later) many labs.
* **Stations as first-class resources.** Boards, probes and power are inventoried, matched by
  label, leased, health-checked with canaries and quarantined when they misbehave.
* **Measurements, not just pass/fail.** Tests declare measurements with units and limits; ROM and
  RAM are tracked per target with regression gates.
* **Trustworthy signal.** A lab failure never turns a run red on its own.

> **Status: proof of concept.** Zephyr only, single machine, trusted lab (see
> [docs/security.md](docs/security.md)). Tested so far against fake boards and a fake QEMU only:
> the hardware drivers (west/nrfutil, esptool, uhubctl, serial) and the example app in
> `examples/` have not yet been run on real devices or compiled with a Zephyr SDK. The full design is in
> [docs/jigworks_specification.md](docs/jigworks_specification.md); the build-out plan is in
> [docs/implementation_plan.md](docs/implementation_plan.md).

## Quickstart (about an hour, most of it hardware setup)

**You need:** Linux or macOS, Python 3.11+, a [Zephyr workspace and SDK](https://docs.zephyrproject.org/latest/develop/getting_started/index.html)
(`west` working), QEMU for emulated tests, and for hardware tests a supported board (the
reference bench uses nRF52840 DKs and an ESP32-S3 DevKitC). See [docs/bench-guide.md](docs/bench-guide.md).

```sh
# not on PyPI yet: install from the repo
pip install "jigworks[hardware] @ git+https://github.com/jigworks-dev/jigworks"
cd your-zephyr-app-repo
jigworks init --board nrf52840dk/nrf52840   # writes jigworks.yaml, tests/hil/smoke.py, lab/stations.yaml
```

1. **Describe your bench.** Edit `lab/stations.yaml`: the probe serial, the console port
   (`/dev/serial/by-id/...`) and, if you have a per-port-power USB hub, its `uhubctl` location.
2. **Check the plan and the lab.**

   ```sh
   jigworks check            # validates the plan, prints the job graph per event
   jigworks lab check        # driver self-checks, then power-cycle + canary on every station
   ```
3. **Run it.**

   ```sh
   jigworks run                       # everything the `manual` event selects
   jigworks run --only emulated       # just QEMU
   jigworks run --only hardware --station nrf52840dk-a
   jigworks report && open ~/.local/share/jigworks/report/index.html
   ```

   Exit codes: `0` passed, `1` failed, `3` incomplete (only lab failures), `2` usage or plan error.
4. **Run on every push.** Add your repo to `~/.local/share/jigworks/config.yaml` and start the daemon:

   ```yaml
   repos:
     - url: git@github.com:you/your-app.git
       poll_interval: 60s
   ```

   ```sh
   jigworks daemon                    # queue, scheduler, poller, health checks
   jigworks status                    # queue, stations, recent runs
   ```

   While a daemon runs, `jigworks run` submits to it and streams the output, so CI and people
   never fight over a board.

A complete example (unit tests on `native_sim`, a smoke test on QEMU and on boards, a timing test
with limits, a ROM-growth gate) is in [examples/zephyr-hil-demo](examples/zephyr-hil-demo).

## Writing a hardware test

```python
from jigworks import Measurement, measures, phase, test, units


@phase(kind="setup")
def flash_and_boot(t):
    t.dut.power.cycle()
    t.dut.flash(t.artifact)
    t.dut.console.expect(r"\*\*\* Booting Zephyr", timeout="10s")


@phase
@measures(Measurement("pair_time").with_unit(units.SECOND).in_range(maximum="2s"))
def pair(t):
    t0 = t.clock()
    t.dut.console.send(b"ble pair\n")
    t.dut.console.expect("Connected", timeout="10s")
    t.measure("pair_time", t.clock() - t0)  # numbers are SI base units (seconds here)


@phase(kind="teardown")
def power_off(t):
    t.dut.power.off()


ble = test("ble", phases=[flash_and_boot, pair, power_off])
```

Teardown phases run whenever setup completed, even after failures and timeouts. Driver errors
become **diagnoses** (`flash_failed`, `device_gone`, `console_silent`, ...) that mark the result
`broken` instead of `failed`, retry it on a sibling station and send the station for a canary.

## Commands

| Command | Does |
| --- | --- |
| `jigworks init` | Scaffold a plan, a sample test and an inventory template |
| `jigworks check [--event E]` | Validate the plan; print the job graph |
| `jigworks run [--event E] [--only KIND] [--test T] [--variant V] [--target X] [--station S]` | Run now (or through the daemon) |
| `jigworks daemon` | Queue, scheduler, poller, health checks, local API |
| `jigworks enqueue <repo> <ref> [--event E]` | Queue a run on the daemon |
| `jigworks githook [--install BARE_REPO]` | A `post-receive` hook that enqueues pushes |
| `jigworks status [run-id]` | Queue, stations, recent runs, or one run |
| `jigworks logs <job-id> [-f]` | Console and runner logs of a job |
| `jigworks report [--out DIR]` | Generate the static HTML report |
| `jigworks lab list \| show \| check \| requalify` | Inventory, state, self-checks, requalification |

Commands that report results take `--json` (versioned envelopes, `{"schema": "jigworks.cli.<cmd>/1", ...}`)
and commands that touch results take `--home` (default `$JIGWORKS_HOME` or `~/.local/share/jigworks`).

## Docs

* [Plan format](docs/plan-format.md) · [Inventory format](docs/inventory-format.md) · [Record format](docs/record-format.md)
* [Bench guide](docs/bench-guide.md) · [Security and trust](docs/security.md)
* [Concept mapping to Jumpstarter, OpenHTF and Allure](docs/concept-mapping.md)
* JSON Schemas for every format: [schemas/](schemas)
* Decisions: [docs/decisions/](docs/decisions)

## Developing Jigworks

```sh
uv sync --group dev
uv run pytest                 # unit + integration tests on fake boards and a fake QEMU
uv run pytest -m e2e_qemu     # real west + QEMU (needs ZEPHYR_BASE and the SDK)
uv run ruff check . && uv run pyright
python -m jigworks.plan.schema   # regenerate schemas/ after changing a model
```

Jigworks tests itself with fake drivers (`driver: fake` in an inventory) whose state lives in
files, so faults (unplugged board, flash failures, silent console) can be injected from tests.

Apache-2.0.
