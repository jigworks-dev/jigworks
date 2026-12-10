# Jigworks

<!-- --8<-- [start:intro] -->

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

> **Status: team-ready (Phase 2a closed).** Zephyr; one coordinator with bench hosts running
> `jigworks agent`; forge statuses, PR approval for forks, an HTTP API and an MCP server. Verified
> on a reference bench of two hosts (nRF52840 DK, ESP32-C3, FRDM-MCXA153): 100 consecutive runs
> across both with no lab failure reported as `failed`, and power cuts, cable pulls and network
> cuts mid-test, each reported `broken`
> ([review](https://jigworks-dev.github.io/jigworks/decisions/0006-phase2a-review/)). Documentation:
> **[jigworks-dev.github.io/jigworks](https://jigworks-dev.github.io/jigworks/)**.

<!-- --8<-- [end:intro] -->

## Quickstart (under an hour)

<!-- --8<-- [start:quickstart] -->

**You need**, before starting the clock:

* Linux for hardware (on macOS, builds and QEMU work; hardware is untested there), Python 3.11+.
* A working [Zephyr workspace and SDK](https://docs.zephyrproject.org/latest/develop/getting_started/index.html):
  `west build -b <your board> samples/hello_world` works.
* Your app's repo. No app handy? Copy `zephyr/samples/hello_world` into a new git repo.
* A supported board on USB: an nRF52840 DK (also needs [nrfutil](https://www.nordicsemi.com/Products/Development-tools/nRF-Util)
  with its `device` command, and SEGGER J-Link) or an ESP32 DevKitC. Tool installs, permissions
  and pitfalls: the [bench guide](https://jigworks-dev.github.io/jigworks/bench-guide/).
* Optional: `qemu-system-arm` for the emulated test, and a USB hub that switches per-port
  power for power-cycling ([bench guide](https://jigworks-dev.github.io/jigworks/bench-guide/#usb-hub-power-switching)).

```sh
# install into the same Python environment as west
pip install "jigworks[hardware]"

cd your-zephyr-app-repo
export ZEPHYR_BASE=~/zephyrproject/zephyr   # if the app lives outside your west workspace
jigworks init --board nrf52840dk/nrf52840   # or esp32c3_devkitc/esp32c3, esp32s3_devkitc/esp32s3/procpu, ...
```

`init` writes `jigworks.yaml` (the plan), `tests/hil/smoke.py` (a hardware test) and
`lab/stations.yaml` (your bench), filled in from the boards it finds on USB: probe serial,
stable console port and, on a switchable hub, the hub port. It prints what it found; plug the
board in first.

1. **Check the plan and the lab.**

    ```sh
    jigworks check            # validates the plan, prints the job graph per event
    jigworks lab check        # driver self-checks for every station
    ```

    Both say what's missing (a tool, a permission, the workspace) and how to fix it.

2. **Run it.**

    ```sh
    jigworks run                       # build, QEMU and hardware: everything `manual` selects
    jigworks run --only hardware       # just the boards
    jigworks report && xdg-open ~/.local/share/jigworks/report/index.html
    ```

    A first run takes a couple of minutes (builds). Exit codes: `0` passed, `1` failed,
    `3` incomplete (only lab failures), `2` usage or plan error.

3. **Run on every push.** Add your repo to `~/.local/share/jigworks/config.yaml` and start the daemon:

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

    Optional, in the same `config.yaml`:

    ```yaml
    api:
      listen: 127.0.0.1:8470             # HTTP API over TCP; every request needs a token
    repos:
      - url: git@github.com:you/your-app.git
        webhook_secret: env:JIGWORKS_HOOK_SECRET   # a verified push webhook polls the repo now
        forge:                           # commit statuses per gate + one PR comment
          token: env:JIGWORKS_GITHUB_TOKEN          # GitHub, GitLab or Forgejo/Gitea
        pull_requests: true              # also run PRs (the plan needs events.pr)
    trust:
      untrusted: wait                    # fork PRs before approval: wait (run nothing) | build
    notify:                              # failures on main, fixes, station quarantines
      - kind: slack                      # slack | matrix (hookshot) | zulip (slack_incoming) | ntfy
        url: env:JIGWORKS_SLACK_WEBHOOK
    report:
      url: https://bench.example.com/jigworks      # where you serve the report; for links
    ```

    `jigworks token create ci --scope submit --scope read` makes a token (scopes: `read`,
    `submit`, `lab`, `admin`). Point your forge's push webhook at `/hooks` (GitHub, GitLab,
    Forgejo and Gitea). Plan events with `cron` (`events.nightly: {cron: "0 2 * * *"}`) run on
    the default branch at those times. The API's OpenAPI document is
    [schemas/openapi.json](https://github.com/jigworks-dev/jigworks/blob/main/schemas/openapi.json).

    With `forge` set, each run posts `jigworks/<project>` and `jigworks/<project>/<gate>`
    statuses (an `incomplete` run stays pending: a lab failure proves nothing) and, when the
    commit is on an open PR, one comment that's edited on every run: gates, failures by
    diagnosis, ROM/RAM changes. If the lab blocked a run, `jigworks override <run> --reason R`
    publishes it as success with your name, but only when every failure has a station diagnosis.

    With `pull_requests: true`, PRs run too. A PR from a branch of the repo, or by someone with
    write access, is trusted. A PR from anyone else's fork is not: nothing of it touches a board
    (with `untrusted: build`, its builds and emulated tests run first) until a maintainer reviews
    the commit and comments `/jigworks approve <sha>` on the PR, or runs
    `jigworks approve <sha>`. Approval is for that commit only. Read
    [security](https://jigworks-dev.github.io/jigworks/security/) before
    turning this on for a public repo.

With two boards of the same kind, a lab failure (unplugged board, flash failure, a console that
goes silent) is retried on the other one; add a canary image per station
([how](https://github.com/jigworks-dev/jigworks/blob/main/examples/zephyr-hil-demo/lab/canaries/README.md)) so Jigworks can tell a broken board
from broken code.

A complete example (unit tests on `native_sim`, a smoke test on QEMU and on boards, a
stability test, a timing test with limits, a ROM-growth gate) is in
[examples/zephyr-hil-demo](https://github.com/jigworks-dev/jigworks/tree/main/examples/zephyr-hil-demo).

<!-- --8<-- [end:quickstart] -->

## Writing a hardware test

<!-- --8<-- [start:writing-tests] -->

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
    con = t.dut.console
    con.send(b"ble pair\n")
    con.expect("Connected", timeout="10s")
    # from the send to the reply's arrival, both stamped next to the board (seconds, SI)
    t.measure("pair_time", con.matched_at - con.sent_at)


@phase(kind="teardown")
def power_off(t):
    t.dut.power.off()


ble = test("ble", phases=[flash_and_boot, pair, power_off])
```

Group main phases into **subtests** to report them separately: a failure stops the rest of its
subtest, not the test. A **checkpoint** stops the test if anything before it failed.

```python
from jigworks import checkpoint, subtest

radio = test(
    "radio",
    phases=[
        flash_and_boot,
        subtest("wifi", [wifi_connect, wifi_throughput]),
        subtest("ble", [ble_advertise, ble_pair]),
        checkpoint(),  # both radios must pass before the soak
        soak,
        power_off,
    ],
)
```

A **monitor** samples a value while a phase runs; its limits apply to every sample, and the
whole series is attached as a CSV:

```python
from jigworks import monitors


@phase
@monitors(
    Measurement("die_temp").with_unit(units.CELSIUS).in_range(maximum="85C"),
    read_die_temp,
    period="500ms",
)
def soak(t): ...
```

The sampling function runs on its own thread, so it should read something the phase isn't
using at that moment (a meter, a gpio, a sysfs file), not the console the phase talks to.

To time output against output, use when the matched text arrived, not when `expect()`
returned (a line may already be waiting in the buffer): `t.dut.console.matched_at` is on the
same clock as `t.clock()`, and so is `t.dut.console.sent_at` (when the last `send()` went out).
Both are stamped on the bench host, so for a remote station the network between it and the
coordinator doesn't count.

```python
    t.dut.console.expect(r"tick \d+")
    t0 = t.dut.console.matched_at
    t.dut.console.expect(r"tick \d+")
    t.measure("tick_period", t.dut.console.matched_at - t0)
```

Stations with a **meter** (a Nordic PPK2) or **gpio** lines wired to the board give tests
current and timing on hardware. Both run next to the board, on the agent for a remote station,
so the network doesn't blur them:

```python
@phase
@measures(Measurement("idle_current").with_unit(units.MICROAMP).in_range(maximum="20uA"))
def idle(t):
    series = t.meter.sample(rate="10kHz", duration="5s")  # attached as meter-1.csv
    t.measure("idle_current", series.mean())  # also p99(), max(), charge()


@phase
@measures(Measurement("button_to_led").with_unit(units.MILLISECOND).in_range(maximum="10ms"))
def response(t):
    t0 = t.dut.gpio.set("button", 1)  # lines named in the inventory
    t1 = t.dut.gpio.wait_edge("led", "rising", timeout="100ms")
    t.measure("button_to_led", t1 - t0)  # times on the bench host's clock
```

Teardown phases run whenever setup completed, even after failures and timeouts. Driver errors
become **diagnoses** (`flash_failed`, `device_gone`, `console_silent`, ...) that mark the result
`broken` instead of `failed`, retry it on a sibling station and send the station for a canary.

<!-- --8<-- [end:writing-tests] -->

## Commands

<!-- --8<-- [start:commands] -->

| Command | Does |
| --- | --- |
| `jigworks init [--board B]` | Scaffold a plan and a sample test; write the inventory from the boards on USB |
| `jigworks check [--event E]` | Validate the plan; print the job graph |
| `jigworks run [--event E] [--only KIND] [--test T] [--variant V] [--target X] [--station S]` | Run now (or through the daemon) |
| `jigworks daemon` | Queue, scheduler, poller, health checks, local API |
| `jigworks enqueue <repo> <ref> [--event E]` | Queue a run on the daemon |
| `jigworks githook [--install BARE_REPO]` | A `post-receive` hook that enqueues pushes |
| `jigworks status [run-id]` | Queue, stations, recent runs, or one run |
| `jigworks agent -i lab/ --coordinator URL` | Serve this host's stations to a coordinator daemon ([remote stations](https://jigworks-dev.github.io/jigworks/remote-agent/)) |
| `jigworks logs <job-id> [-f]` | Console and runner logs of a job |
| `jigworks report [--out DIR]` | Generate the static HTML report |
| `jigworks lab list \| show \| check \| requalify` | Inventory, state, self-checks, requalification |
| `jigworks lab drain \| undrain <station>` | Take a station out of scheduling (after its current job), or return it |
| `jigworks lab lease <station\|labels> [--for 30m]` | A Python shell with a station's handle; it's reflashed with its canary afterwards |
| `jigworks repro <job-id> [--station S]` | Rebuild a job's commit, rerun it on the same station, compare outcome, toolchain and environment |
| `jigworks env show \| list \| diff A B \| adopt PATH \| forget PATH \| prune` | Environments: what a project's builds resolve to here, by key; what changed between two (keys or run ids); register a workspace so plans naming it can use it; delete built ones unused for 90 days |
| `jigworks approve <sha>` | Let a fork PR's commit run on hardware (after you've reviewed it) |
| `jigworks token create \| list \| revoke` | API tokens for the daemon's TCP listener |
| `jigworks override <run-id> --reason R` | Publish a run the lab blocked as success (station failures only) |
| `jigworks triage link \| unlink \| list` | Tie a diagnosis code or test to a known issue; shown in reports and PR comments |

Commands that report results take `--json` (versioned envelopes, `{"schema": "jigworks.cli.<cmd>/1", ...}`)
and commands that touch results take `--home` (default `$JIGWORKS_HOME` or `~/.local/share/jigworks`).

<!-- --8<-- [end:commands] -->

## Docs

The documentation site is **[jigworks-dev.github.io/jigworks](https://jigworks-dev.github.io/jigworks/)**
(built from `docs/` and this README with MkDocs; `uv run --group docs mkdocs serve` previews it).

* [Plan format](https://jigworks-dev.github.io/jigworks/plan-format/) · [Inventory format](https://jigworks-dev.github.io/jigworks/inventory-format/) · [Record format](https://jigworks-dev.github.io/jigworks/record-format/)
* [Bench guide](https://jigworks-dev.github.io/jigworks/bench-guide/) · [Remote stations](https://jigworks-dev.github.io/jigworks/remote-agent/) · [macOS](https://jigworks-dev.github.io/jigworks/macos/) · [Security and trust](https://jigworks-dev.github.io/jigworks/security/) · [Adopting Jigworks](https://jigworks-dev.github.io/jigworks/adopting/)
* [Operating Jigworks](https://jigworks-dev.github.io/jigworks/operating/) · [HTTP API reference](https://jigworks-dev.github.io/jigworks/api/) · [MCP server](https://jigworks-dev.github.io/jigworks/mcp/)
* [Concept mapping to Jumpstarter, OpenHTF and Allure](https://jigworks-dev.github.io/jigworks/concept-mapping/)
* JSON Schemas for every format: [schemas/](https://github.com/jigworks-dev/jigworks/tree/main/schemas)
* Decisions: [docs/decisions/](https://github.com/jigworks-dev/jigworks/tree/main/docs/decisions)

## Developing Jigworks

<!-- --8<-- [start:developing] -->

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

<!-- --8<-- [end:developing] -->
