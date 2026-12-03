# 0003 · Phase 1 (POC) review on the reference bench

Status: Phase 1 closed (Dec 2026). Criteria 2 and 3 are met on the bench. Criterion 1's
timed test by someone new is deferred by the maintainer and carried into Phase 2; a rehearsal
of the README stands in for it until then.

## Bench

Raspberry Pi 4 (Debian 13, aarch64) with 2× nRF52840 DK and 2× ESP32-C3 DevKitC on a VIA VL817
hub with per-port power switching (`uhubctl`, `ppps`). The hub has two hub chips: `1-1.2` and
`1-1.2.4`. Zephyr v4.2.0, Zephyr SDK 0.17.2. The inventory and helper scripts live on the bench
host (`~/bench`), not in this repo.

## Success criteria

| # | Criterion | Result |
| --- | --- | --- |
| e2e | Real QEMU run in CI | Passing; nightly and on demand (`e2e-qemu.yml`) |
| 1 | `pip install` to a passing HIL run in < 60 min | **Deferred** (the test by someone new). Rehearsal by the developer: < 4 min from `pip install` to a passing hardware run, for nRF52840 and for ESP32-C3 (fresh venv and Jigworks home, `hello_world` as the app, Zephyr already working). Not a substitute: the rehearser knew the tool. |
| 2 | 100 consecutive hardware runs, no lab failure reported as `failed` | **Met**: 100/100 runs passed. 400/400 jobs (200 builds, 200 board tests on nRF52840 and ESP32-C3), no retries, nothing flaky. Nothing to audit. |
| 3 | Unplug: `broken` + station diagnosis, re-queued (sibling), station `suspect`/`quarantined`, port off | **Met (automated)**: 20/20 power cuts mid-test (10 nRF52840, 10 ESP32-C3), every check passed: `device_gone`, retry passed on the sibling, station suspect, port left off. **Guided cable pulls**: first round 5/6 (the sixth exposed a lab failure reported as `failed`, fixed by decision 0004); after the fix, nRF52840 3/3, plus 2 pulls the drill script mis-timed that Jigworks still handled correctly (`broken`, station diagnosis, retry passed on the sibling). |

Soak note: runs were sequential, so the matcher picked the same ready station every time
(esp32c3-a, nrf52-b); the siblings were exercised by the drill, not the soak.

## What the bench found

Bugs that the fakes didn't catch, all fixed:

* **ESP32 shares one UART between flashing and the console.** esptool and the open console
  collided, and the collision was misdiagnosed as `device_gone`. Now the console steps aside
  during flash/erase/device_id, esptool runs with `--after no_reset`, and the console resets the
  chip with an RTS pulse so the boot banner is caught.
* **Power cycles remove USB-serial ports.** On USB-powered boards the console port disappears
  with the power. The console now releases the port before power off and reattaches after power
  on. Boards left off by teardown are powered before consoles are opened.
* **Linux re-powers switched-off ports** unless the port's sysfs `disable` file is written;
  `uhubctl` needs that file writable (bench udev rule for the hub, `dialout` group).
* **nRF52840 DK J-Link needs ≥ 5 s off.** With 2 s it came back in the wrong USB mode (no VCOM)
  in 4 of 8 cycles; default `off_time` is now 5 s.
* **QEMU 10 drops the first console input** after start; the console primes it with a NUL.
* **Shell input before the prompt is dropped**: example tests wait for the prompt.
* **Tools outside PATH**: `uhubctl` in `/usr/sbin`; `west`/`esptool` next to Jigworks's Python.
* **West commands must run inside the west workspace** (builds, Twister).
* **nrfutil rejects extensionless artifact files**: each attempt now gets the artifact laid out
  under its original file names.
* **Maintenance (requalify, background canaries) left stations `leased`**; station locks were
  per Jigworks home instead of host-wide.
* **A run refused a gap it didn't select** (`lab_no_target` for an unselected test).

Drill design lessons:

* A cut must land mid-test. The smoke test is over ~160 ms after boot and `uhubctl off` takes
  ~2 s, so the cut hit teardown. The drill now cuts during the 20 s `stability` test.
* Repeated cuts trip the health threshold by design (~3 station breaks in ~20 min → quarantine);
  the drill requalifies between cuts as an operator would after replugging.

## A stuck hub port stalls the whole hub

During the drill, port 3 of hub chip `1-1.2` stopped enumerating anything plugged into it: the
board on it and, swapped in, an ESP32-C6 failed with `device not accepting address, error -71`.
The same boards worked on other ports, and neither a 45 s power-off nor a physical replug helped.

While that port was powered, the kernel retried enumeration indefinitely, and every request to
the hub stalled. `uhubctl on` for healthy ports on the same hub took 20–60 s and timed out, so
a healthy station failed requalify. Writing `1` to the port's sysfs `disable` file stopped the
retries at once.

Changes (5de8cdf):

* `uhubctl` `off()` writes the sysfs `disable` file first, which works while the hub is stuck.
* A failed or timed-out `on()` switches the port back off.
* A console port that never appears after power on: power the port off, then fail with the new
  station diagnosis `port_not_enumerating`.

Verified on the bench against the bad port: it is left off and the rest of the hub responds in
~1.4 s, while all four real stations still pass power-cycle canaries.

Still rough: a `uhubctl` stuck in the kernel can't be killed until the kernel lets go, so that
call blocked ~2 min despite its 20 s timeout. The bench works around the port by leaving it
unused.

## A silent target behind a connected probe was reported `failed`

In the guided cable-pull drill (6 pulls: 3 ESP32-C3, 3 nRF52840), one nRF52840 DK target went
silent mid-test while its J-Link stayed connected: no USB disconnect in the kernel log until the
test's own power-off. The expect timed out and was diagnosed `expect_timeout` (code), so the job
was `failed` without a retry. The guided script also mistook the test's power-off for the pull.

Fixed: decision 0004 (`console_went_silent`, station-kind; `hang_confirmed` after two with
healthy canaries), and the guided script ignores ports that Jigworks itself switched off.

## Guided drill fixes from the rerun

* Ctrl-C on `jigworks run` let a running test finish (and retry), so an interrupted drill
  left its run holding the writer lock and the station for a minute or more; restarts then
  failed. Ctrl-C now stops running tests like a timeout (teardown still runs) and records the
  attempt `skipped`/`cancelled`.
* Jigworks reacts to a lost device within ~40 ms (console released, port switched off), before
  udev removes the port's /dev link, and a `send` to a lost device wasn't in the action log, so
  the drill script mistook some pulls for the test ending on its own. Fixed in both.

## README rehearsal

Followed the quickstart literally on the bench. Found and fixed (393af96):

* `jigworks init` left every identifier as `CHANGE-ME`; it now detects connected boards
  (probe serial, console path, switchable hub port, ESP32 flash/console settings) and prints
  switched-off ports and the hub's udev rule when needed.
* An app outside the west workspace without `ZEPHYR_BASE` failed its build after 50 s with
  "exit code 1"; `check` now warns and `run` stops before building, with the fix.
* Build failures show their error line; narrowed runs don't build unused targets.

## Inspiration review

The spec asks each gate to review Jumpstarter, OpenHTF and Allure. Phase 1 had no outside users,
so the evidence is what the bench taught.

| | Borrow (candidates for Phase 2a) | Diverge (still valid?) | Interoperate or replace |
| --- | --- | --- | --- |
| Jumpstarter | Its exporter/client split is the shape of the 2a remote agent: drivers stay on the bench host, the lease token is the only credential. | Jigworks keeps one process for local labs (no agent unless remote). Still valid: the whole Phase 1 bench needed none. | No evidence yet. Revisit when the agent exists: could a Jumpstarter exporter back a Jigworks station? |
| OpenHTF | **Monitors**: the silent-console detection (0004) and the stability test's ping loop are hand-made monitors; a `@monitors` primitive would have made both a few lines. **Diagnosers**: the pattern held up (`console_went_silent`, `hang_confirmed` slotted in without engine changes). | Each attempt runs in a child process with parent-owned teardown, not OpenHTF's in-process executor. Still valid: it is what made Ctrl-C, timeouts and unplugs end in teardown every time. | No. No production-test records to import yet. |
| Allure | **Categories**: judging the drills meant reading each attempt's diagnoses by hand; grouping `broken` by diagnosis code in the report would have answered "why" at a glance. | `broken` means lab-caused here, where in Allure it means an unexpected error. Keep ours, and say so in the export docs if export happens. | No user has asked for Allure export. |

## Open items (carried into Phase 2)

* Criterion 1: timed README test by someone new (deferred). Repo access: the repo is private,
  so the README's `pip install git+https://...` needs collaborator access, a public repo or a
  wheel.
* Hub label 4 (nrf52-a): two of its pulls silenced the target while the J-Link stayed
  connected (no USB disconnect until teardown). Handled correctly since 0004, but worth
  checking that board's cable and connector.
* The `timing` test needs GPIO jumpers on an nRF52840 DK; it hasn't run on hardware.
* nRF `dut_id` falls back to the J-Link serial (no `nrfjprog`); read it with `nrfutil`.
* Bound the time a hung `uhubctl` can block (run it detached and abandon it after the timeout).
