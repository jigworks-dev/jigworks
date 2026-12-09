# 0006 · Phase 2a (team-ready) review

Status: Phase 2a closed (Dec 2026), on the gate as changed by
[decision 0005](0005-phase2a-gate-without-outside-teams.md): every criterion passes on the
reference bench and in CI. No outside team has used Jigworks yet; what that leaves unchecked is
listed under **What the gate doesn't prove**.

## Bench

The Phase 1 bench, now two bench hosts behind one coordinator:

* **Raspberry Pi 4** (`jigworks agent`): 2× nRF52840 DK and 2× ESP32-C3 DevKitC on the VIA
  VL817 hub with per-port power; an INA219 current sensor in series with one DK; GPIO wired to
  the other DK's button 1 and LED 1.
* **Orange Pi 5** (`jigworks agent`, over Tailscale): NXP FRDM-MCXA153 (pyOCD).
* **Coordinator**: the daemon on a MacBook, building with the Zephyr SDK 0.17.2.

Zephyr v4.2.0. Releases 0.2.0 to 0.6.0 on PyPI.

## Success criteria

| # | Criterion | Result |
| --- | --- | --- |
| G | 100 consecutive hardware runs across both agents, no lab failure reported as `failed` (decision 0005; was: two outside teams for a month) | **Met** on the second attempt: 100/100 (50 blinky on the Pi's DKs, 50 ticker on the Orange Pi's MCX), no retries, nothing flaky or marginal, 22 min. The first attempt was 98/100: both failures were lab timing reported as `failed` by a test that timed console lines on the coordinator (see below). |
| 1 | `pip install` to a passing HIL run in < 60 min | **Met** by the clean-environment rehearsal (decision 0005): a new account on the Pi, 0.6.0 from PyPI, only the README: **3 min 54 s** to a passing run on QEMU and an nRF52840 DK. Prerequisites (Zephyr, SDK, nrfutil) untimed, as the README lists them. The rehearser knew the tool. |
| 2 | Commit status on GitHub and one more forge | **Met as specified**: live on GitHub (`jigworks-dev/jigworks-demo-fw`: per-gate statuses, one PR comment edited in place); GitLab and Forgejo/Gitea against recorded API responses. Overrides publish success with who and why (tests). |
| 3 | An untrusted PR never reaches hardware without approval for that commit | **Met in integration tests** (fork PR → no lease until approval; a new push resets it). Not run live from a real fork: that needs a second GitHub account. |
| 4 | Remote agent: equivalent records, unplug drill through it | **Met**: the fake-driver suite runs a second time through a loopback agent in CI, records compared local vs remote. Through the agents: power cut 2/2, cable pull 3/3, soaks of 20/20 and 40/40 before this gate's 100/100. |
| 5 | Network cut mid-test is `broken` with a station diagnosis | **Met**: Orange Pi Ethernet pulled mid-test, 2/2 `broken` with `agent_unreachable`, the station back to `ready` on its own. The first drill found a short outage (under the 15 s lost-agent limit) timing out a console `expect` as the test's fault; fixed before the rerun. |
| 6 | A power gate on hardware fails a push that raises idle current, with the trace | **Met** with an INA219 standing in for the PPK2: 18.6 µA passed; a commit keeping the console up idled at 774 µA and failed the gate and the run, the trace drawn on the report page. The PPK2 driver is tested on fakes only. |
| 7 | The same suite on SQLite and PostgreSQL | **Met**: CI runs every test on both. |

Everything in the spec's Phase 2a scope shipped: the remote agent, `gpio` and `meter` drivers,
`repro`, `drain` and interactive leases, the pytest runner, webhooks, schedules and the TCP API
with tokens, forge and chat adapters, trust levels and approval, driver guardrails, and the MCP
server. Also, not in the original scope: measurement gates on a test's measurement against a
baseline, and a release workflow that refuses tags whose commit didn't pass CI.

## What the bench taught

Bugs the fakes didn't catch, all fixed:

* **Console timing across the network.** Test code runs on the coordinator (D20), so console
  lines arrive with Wi-Fi and Tailscale jitter. The fix is in layers: the agent stamps each
  chunk when it reads it, the coordinator plays lines out with their bench-host spacing (a
  fixed clock offset; re-estimating it bunched lines together), and `console.matched_at` /
  `sent_at` give tests bench-host times. The soak showed the last layer is the one that
  matters: a test that times lines with `t.clock()` still measures the network (0.4 s off in
  one run). The README, the spec and the demo firmware now all time with `matched_at`.
* **A probe's serial port delivers the first lines after a flash late, in one batch**
  (J-Link VCOM, ~0.9 s). Timing tests skip the first event after boot.
* **Short network outages.** An outage under the 15 s lost-agent limit timed out a console
  `expect` as a code failure; it is now `broken` with `agent_unreachable`, like a longer one.
* **The daemon's run queue raced its event logs.** A run claimed the moment it was queued
  wrote its events to one log while its client followed another, and waited forever. It showed
  up as rare CI hangs (twice) before it was understood; the first was papered over in the MCP
  client.
* **Bench wiring is easy to get wrong and hard to see.** The GPIO response test took four
  rounds: wires on the wrong DK, on P1.x instead of P0.x, button and LED swapped, a canary image
  on the board during diagnosis. `gpioget` and `pinctrl` checks went into the bench guide.
* **Idle current on a DK depends on its on-board debugger** (12.7–18.6 µA between runs in
  default power mode), so the demo's limit is 30 µA with a marginal line at 22 µA.

And about the project:

* **CI was red across several pushes, including the commit tagged 0.5.0.** Local checks
  didn't match CI's (`ruff format` also formats Markdown code blocks), and timing tests assumed
  a fast runner. Releases now wait for CI, and timing tests check schedules and bounds relative
  to the runner, not wall-clock tolerances.
* **No outside team signed up**, so the gate's month never started and every milestone after
  M3 was built on the author's assumptions. Decision 0005 replaced that part of the gate.

## What the gate doesn't prove

* **Other labs.** Every run was on the author's hubs, probes and boards. Other hubs (per-port
  power quirks), other probes (CMSIS-DAP, ST-LINK), and boards outside nRF, ESP32 and MCX are
  untested on hardware.
* **A newcomer's time.** The rehearsal checked the steps and the docs; someone new would be
  slower, and would hit different gaps.
* **Live untrusted PRs** (criterion 3) and **a live second forge** (criterion 2).
* **Long-running operation.** The coordinator ran as a background process on a laptop, not a
  service with weeks of uptime; the longest unattended stretch was the 22-minute soak.

## Inspiration review

Evidence is what Phase 2a's bench and code showed, since there were no outside users.

| | Borrow (candidates for Phase 2b) | Diverge (still valid?) | Interoperate or replace |
| --- | --- | --- | --- |
| Jumpstarter | **Storage and shell drivers**: 2b's Yocto boards need an SD-mux or USB storage driver and a shell driver; Jumpstarter's catalog is the reference for their interfaces. **Network exporter design** for 2b's network fixtures. | HTTP per driver call plus a WebSocket per lease (D18), not gRPC with a controller and router. Still valid: it worked over Tailscale and Wi-Fi with one process per bench host, and test code stays on the coordinator (D20). Lease selectors over many labs stay Phase 3. | No. No adopter runs Jumpstarter exporters; revisit at Phase 3 if a lab that does asks. |
| OpenHTF | **Multi-dimensional measurements**: the response test reports p50 and max as two scalars plus a CSV of 40 edges, and the power test a mean plus a trace. A measurement over a series (with per-sample limits) would carry both. | Plan-level limits override a test's (one test, many boards); the pytest runner keeps pytest's own model and maps tests to phases. Both still valid: the demo's power test changed limits per board without touching the test. | No production-test records to import. |
| Allure | **History across runs per test** (a soak's or a week's outcomes and measurement trend in one view): auditing the soaks took a script over `run.json` files. **Timeline** (which station ran what, when): the soak ran three stations in parallel and nothing shows that. | `broken` means lab-caused, not "unexpected error". Still valid: it is what kept criteria G and 5 checkable. | No user has asked for Allure export. |

## Open items (carried into Phase 2b)

* Criterion 3 live: a fork PR from a second GitHub account against the demo repo.
* A PPK2 on the bench, to run the meter driver on real hardware.
* The reference bench's coordinator as a service (systemd or launchd) with a nightly
  scheduled run, instead of a background process on a laptop.
* ESP32-C3 stations through the Pi's agent: not in the soak (only nRF and MCX projects ran).
* Hub `1-1.2` port 3 still doesn't enumerate anything; the bench leaves it unused.
* The rehearsal account on the Pi (4.3 GB) can be removed.

## Next

Phase 2b (Linux and simulation) may start. Its gate (spec): one Yocto project and one
multi-node BLE or IP test suite run in CI on QEMU/bsim and real boards. A Phase 2b plan comes
first, in the shape of the Phase 2a plan, with the borrow candidates above as inputs.
