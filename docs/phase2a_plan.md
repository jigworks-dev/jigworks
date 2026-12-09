# Jigworks: Phase 2a plan (team-ready)

**Status: closed (Dec 2026).** Review: [decision 0006](decisions/0006-phase2a-review.md).

Companion to [jigworks_specification.md](jigworks_specification.md) and the Phase 1
[implementation plan](implementation_plan.md), whose guiding rules (§1) still apply. Phase 1
closed in [decision 0003](decisions/0003-phase1-review.md).

**The claim to prove:** teams other than the author can adopt Jigworks on their own Zephyr labs
and keep using it: it reports to their forge, it is safe to point at pull requests, and an
operator can run a lab of more than one host without reading the code.

**Exit gate (spec, changed by [decision 0005](decisions/0005-phase2a-gate-without-outside-teams.md)):**
criteria 1–7 and G below pass on the reference bench and in CI. The gate was "two or more teams
outside the author run it on their own labs for a month"; it no longer waits on outside teams.

---

## 1. Success criteria

| # | Criterion | How it's checked |
| --- | --- | --- |
| G | 100 consecutive hardware runs across both bench agents, no lab failure reported as `failed` (was: two outside teams for a month, decision 0005) | `tests/bench/soak.sh` from the coordinator; every non-passing job audited by hand |
| 1 | `pip install` to a passing HIL run in < 60 min (carried from Phase 1) | Clean-environment rehearsal (decision 0005): a fresh user account, the package from PyPI, only the README and adopter guide, timed; gaps found are fixed in the docs |
| 2 | Commit status on GitHub and one more forge: `passed`/`failed` final, `incomplete` pending, overrides published as success with who and why | Integration tests against recorded forge APIs; live on the reference repo |
| 3 | An untrusted pull request never reaches hardware without a maintainer's approval for that commit | Integration test: fork PR → no lease issued until approval; a new push resets it |
| 4 | Remote agent: a test run through `jigworks agent` gives a record equivalent to local mode, and the unplug drill passes through it | The local-vs-daemon equivalence test extended to remote; `power_drill.py` against a second bench host |
| 5 | Cutting the network to an agent mid-test is `broken` with a station diagnosis, never `failed` | Fake-network test plus a bench drill (pull the agent host's Ethernet) |
| 6 | A power gate on hardware: a push that raises idle current past its limit fails, with the current trace attached | PPK2 on an nRF52840 DK in the example project |
| 7 | The same test suite passes on SQLite and PostgreSQL | CI matrix |

---

## 2. Decisions to make (proposed defaults)

Numbered on from Phase 1's D1–D11.

| # | Question | Proposed default | Needed by |
| --- | --- | --- | --- |
| D12 | How do outside teams install it? | **Publish to PyPI** as `jigworks` 0.2 (and make the repo public). The README's `git+https` line fails on a private repo. The maintainer decides; milestone 3 needs it. **Decided in M3:** PyPI from 0.2 via trusted publishing; the sdist ships only the package. The repo is public since 0.2.0 (docs, decisions and bench fixtures are read there). | M3 |
| D13 | HTTP stack for the TCP API, WebSockets and OpenAPI | **FastAPI on uvicorn**, serving the existing UDS API and a TCP listener from one app. OpenAPI comes from the same Pydantic models, as the spec asks. Replaces the stdlib server. | M2 |
| D14 | API auth before OIDC (Phase 3) | **Done in M2:** tokens in `<home>/tokens.json` (mode 0600, stored hashed; `jigworks token`, so the CLI never rewrites a hand-edited `config.yaml`), scopes `read`, `submit`, `lab`, `admin` (`agent` arrives with M5). Over TCP a run must name a configured repo. Leases get their own short-lived tokens. TLS is the operator's reverse proxy. | M2 |
| D15 | Triggers for labs behind NAT | **The poller stays the default**; webhooks are optional, for labs with an ingress. **Done in M2:** a verified push/tag webhook makes the daemon poll that repo now (the poller's rules decide what runs). PR webhooks and PR polling (`refs/pull/*/head` via `git ls-remote`, no forge API needed) wait for M4's trust levels, since PR code is untrusted. | M2, M4 |
| D16 | Forge credentials | A fine-grained token per forge in `config.yaml` (GitHub, GitLab, Forgejo/Gitea). A GitHub App comes later, when someone asks. **Done in M3:** `repos[].forge.token` (`env:NAME`); the forge and project are inferred from the repo URL for github.com, gitlab.* and codeberg.org. Test code can read the token from the environment: acceptable while all code is trusted; M4 scrubs it for untrusted runs. | M3 |
| D17 | Who counts as trusted | Pushes to branches of the polled repo and PRs whose author has write access are `trusted`; fork PRs are `untrusted`. Approval is per commit (`jigworks approve <sha>` or a `/jigworks approve` PR comment by a maintainer); any new commit needs a new approval. **Done in M4:** the approve comment must name the commit (`/jigworks approve <sha>`), so a push racing the comment isn't approved; without a forge every PR is untrusted; a commit on no branch or tag is untrusted whoever submits it; `trust.untrusted: wait` (default) or `build` decides whether untrusted builds run before approval, since builds execute PR code as the daemon's user. | M4 |
| D18 | Remote agent protocol | HTTP calls per driver method (`POST /stations/{id}/power/on`), WebSocket per lease for console bytes, meter samples and heartbeats, JSON messages with a JSON Schema each. Artifacts are pushed to the agent by hash (it caches them). The coordinator holds the queue; agents hold station locks and run teardown. | M5 |
| D19 | What a lost agent means | No heartbeat for 15 s: the attempt is `broken` with `agent_unreachable` (station kind), the agent's stations are `suspect`, and the agent runs teardown on its own when its lease expires. Same rules as a lost device. | M5 |
| D20 | Where test code runs with a remote agent | **On the coordinator**, calling drivers over the network (as the spec's identical-handle rule implies). Tests that need tight timing use gpio/meter primitives that run on the agent (`wait_edge`, `sample`), not round trips. | M5 |
| D21 | gpio and meter libraries | `gpiod` (libgpiod v2 bindings) on the agent host; `ppk2-api` for the Nordic PPK2. Both behind `jigworks[hardware]`. | M7 |
| D22 | MCP server | The official `mcp` Python SDK, stdio transport, tools mapping to API calls (no new logic). | M8 |
| D23 | PostgreSQL in CI | A GitHub Actions service container; the index layer is already SQLAlchemy Core. | M1 |

---

## 3. Milestones

About 16 weeks for one engineer, matching the spec's ~4 person-months. Each milestone ends
with a demo and the tests that keep it working. Weeks are estimates; order is by dependency and
by what a first outside team needs.

### M1 · Phase 1 leftovers, Postgres, formats (1 week)

**Build**

- Postgres CI matrix (D23); fix whatever SQLite-only SQL it finds.
- nRF `dut_id` via `nrfutil device` (no `nrfjprog`); bound a hung `uhubctl` (run detached,
  abandon after the timeout, mark the station `suspect`).
- Format compatibility: fixtures of v1 plan, inventory and record files that every later version
  must keep loading (spec: "format churn breaks adopters").
- Release plumbing: version from git tags, a wheel and sdist built in CI, changelog.

**Demo:** CI green on both databases; a tagged pre-release wheel installs on the Pi.

### M2 · TCP API, tokens, webhooks, schedules (2 weeks)

**Build**

- FastAPI app (D13) on the UDS socket and an optional TCP listener: `POST /runs`, `/runs/{id}`,
  `/jobs/{id}`, `/jobs/{id}/record`, `/jobs/{id}/attachments`, `/stations`, `/leases`. The CLI
  client moves over unchanged. OpenAPI document generated and committed like the schemas.
- Tokens with scopes (D14); `jigworks token create|list|revoke`.
- Webhook receiver for GitHub, GitLab, Forgejo/Gitea push and PR events (signature checked);
  the poller learns PR heads through the forge API (D15).
- Cron schedules from scheduled events (`croniter`), run by the daemon.

**Tests:** API contract tests from the OpenAPI document; signature checks with recorded
payloads; schedule firing with a fake clock.

**Demo:** a GitHub webhook and a nightly schedule both start runs on the bench daemon.

### M3 · Forge and chat adapters; first outside team (2 weeks; the team: see decision 0005)

**Build**

- Commit status per gate plus a summary (GitHub, GitLab, Forgejo); `incomplete` → pending.
- PR comment, edited in place: status counts, diagnosis categories, ROM/RAM deltas, links.
- Chat: failures on main and quarantines to Slack, Matrix or Zulip (incoming webhooks).
- `jigworks override <run-id> --reason R` (only all-`station` non-passing jobs), published as
  success with who and why.
- Report: **categories**, grouping non-passing jobs by diagnosis code (from the inspiration
  review), plus `jigworks triage link` for known issues.
- PyPI release 0.2 (D12) and an adopter guide: what to set up, what to send back.

**Tests:** adapters against recorded forge API responses; override refusal on a `test`-kind
diagnosis.

**Demo:** a PR on the reference repo gets per-gate statuses and one PR comment from the bench.
**Then hand 0.2 to the first outside team**; their month starts here. Run criterion 1's timed
test with them.

### M4 · Trust, approval, guardrails, operator commands (2 weeks)

**Build**

- Trust levels and per-commit approval (D17): untrusted runs build and run emulated tests, and
  their hardware jobs wait as `pending_approval`; the PR comment says how to approve.
- Driver guardrails: flash drivers refuse fuse, option-byte and debug-lock writes (APPROTECT,
  eFuse burns) unless the station allows it; Twister hardware variants become `trusted`-only.
- Teardown reflash: stations with a canary are reflashed with it before returning to `ready`.
- Untrusted runs get a scrubbed environment: no forge tokens, chat URLs or other daemon
  secrets reach their builds and tests (M3 left them readable, fine for trusted code only).
- `jigworks lab drain <station>` and `undrain`; `jigworks lab lease <selector> [--for 30m]`
  dropping into a Python shell with the station handle; `jigworks repro <job-id>` rebuilding
  from stored provenance (D5's saved build metadata) and rerunning on a local or leased station.

**Tests:** a fork PR never gets a lease until approval, and a new push resets approval;
guardrail refusals per driver with the commands they would have run.

**Demo:** a fork PR waits for approval, runs on approval; `repro` reruns a failed job on the
bench.

### M5–M6 · Remote station agent (4 weeks)

**Build**

- `jigworks agent` on a bench host: serves its inventory's stations (D18), holds the
  host-wide station locks, streams console and heartbeats over WebSocket, caches artifacts by
  hash, runs teardown itself when a lease expires (D19).
- A remote implementation of the `Station`/`Node` handle and driver protocols. Tests can't
  tell the difference (D20).
- Coordinator side: agents register with an `agent` token; the matcher sees their stations;
  canaries, requalify and health run through the agent.
- `jigworks lab check` and `status` show each agent and its link health.
- Bench drills against an agent: power cut, cable pull, network cut (criteria 4 and 5).

**Tests:** the whole fake-driver scenario suite runs a second time through a loopback agent;
network faults (drop, delay, half-open connection) in-process; record equivalence local vs
remote.

**Demo:** the Pi runs `jigworks agent` and a second machine runs the daemon. The soak (20 runs)
and the drills pass across the network. **Second outside team** if their lab needs more than
one host.

**Status (M5):** agent, remote handle, registration, D19 rules, the loopback suite (CI) and the
fault tests are done. On the bench, a MacBook coordinator drove the Pi agent's boards (leases,
flashing, canaries) and passed the agent-freeze drill. The 20-run soak across the network (build on
the Mac, blink test on the Pi's boards) passed 20 of 20 after adding console timestamps; the first
soak failed one run on Wi-Fi jitter (the D20 risk, now handled by a jitter buffer).

A second bench host, an Orange Pi 5 with an NXP FRDM-MCXA153 (pyOCD) reached over Tailscale,
joined the same coordinator; a 40-run soak across both agents passed 40 of 40. Drills through the
agents (`tests/bench/`, run from the coordinator):

* **Power cut** (criterion 4, `power_drill.py`, power cut over SSH on the agent's host): 2/2.
* **Cable pull** (`unplug_guided.py`, 3 pulls on the Pi's DKs): 3/3. In one, the retry's board
  didn't enumerate; Jigworks quarantined it and passed on the replugged one.
* **Network pull** (criterion 5, `net_drill_guided.py`, the Orange Pi's Ethernet): the first run
  found a bug, fixed with a regression test: an outage shorter than the 15 s lost-agent limit made
  a short console `expect` time out as the test's fault. Re-run after the fix: 2/2 `broken`
  with `agent_unreachable`, including a cable back in after ~10 s; the station returned to
  `ready` on its own both times.

**M5 done** (0.4.0). M6's second outside team was dropped with decision 0005.

The bench work also fixed console timing (`console.matched_at`, serial stamping), agent station
edits that never reached the coordinator, and canary-length CLI timeouts.

### M7 · gpio, meter, monitors, richer test kit (3 weeks)

**Build**

- `gpio` driver (`set`, `get`, `wait_edge` on the agent host, D21); the example's `timing` test
  runs on hardware (needs the jumpers).
- `meter` driver: PPK2 `sample(rate, duration)` → series attachment plus summary measurements
  (mean, p99, max).
- Test kit: `@monitors` (a series sampled during a phase), checkpoints, subtests, marginal
  limits (`passed` with a marginal flag, shown in the report), custom diagnosers.
- Example project: an idle-current test with a limit and a power gate (criterion 6).

**Tests:** each primitive on fakes; monitors stop cleanly on phase failure and timeout.

**Demo:** a push that disables sleep mode fails the power gate, with the current trace in the
report.

**Bench result (criterion 6), 2026-12-07.** An INA219 module stood in for the PPK2: its 0.1 Ω
shunt swapped for 10 Ω (1 µA steps up to 4 mA), on the Pi's I2C bus and in series across an
nRF52840 DK's P22 (SB40 cut). Its zero error, 3 µA, is subtracted (`offset`). Two pushes to a
copy of the demo with the power test on push, through the Pi's agent:

* the plan as shipped: `passed`, idle 18.6 µA (limit then 20 µA, now 30 µA);
* a commit that keeps the console up while idle: idle 774 µA, the `power` gate and the run
  `failed`, the trace drawn on the run's report page with the limit it broke.

Idle current on this DK in its DEFAULT power mode varies from run to run (12.7 to 18.6 µA over
five runs), above what the nRF52840 itself draws: the on-board debugger leaks into it. The
example's limit is 30 µA, marginal above 22 µA; a lab that needs tighter limits uses `nRF ONLY` mode and a
probe that doesn't need the on-board debugger, or a PPK2 in source mode.

**Bench result (gpio response), 2026-12-08.** The demo's `response` test on the other DK, with
the Pi's GPIO wired to button 1 (open-drain) and LED 1: 40 edges (20 presses and their
releases) driven from the Pi, LED 1 following each one in 63 µs median, 100 µs at most, timed on
the Pi through the agent. That is well inside the 1 ms marginal line.

**M7 done** (0.5.0). Gates on a test's measurement change (`delta_pct` against a baseline) are
not scheduled yet; M8 is next.

### M8 · pytest runner, MCP, docs, the gate (2 weeks)

**Build**

- pytest plugin: tests written in pytest get the station handle as a fixture, and their results
  become test records (spec risk: "test kit overlaps with pytest habits").
- `jigworks mcp` (D22): run, status, record, lease and repro as MCP tools.
- Docs: adopter guide, operator guide (agents, tokens, TLS proxy), the API reference from
  OpenAPI.

**Then:** the gate review (`docs/decisions/`), with criterion results, the rehearsal and the
soak (decision 0005), and the inspiration review for Phase 2b.

**Status (M8), 2026-12-08.** Done:

* **pytest runner** (`runner: pytest`, not a plugin adopters install: the attempt runs pytest
  with Jigworks's fixtures `jigworks`, `dut`, `station`). Each test is a phase and a case; the
  test kit's limits and diagnosis rules apply. The demo's `smoke-pytest` passed on QEMU and on
  an nRF52840 DK through the Pi's agent.
* **`jigworks mcp`** (D22), twelve tools over the daemon's API, through the Unix socket or TCP
  with a token, tested with the SDK's own client and over stdio against the bench daemon.
* **Docs:** the operator guide (`docs/operating.md`), the API reference generated from OpenAPI
  (`docs/api.md`, with each call's scope), `docs/mcp.md`.

Also done after 0.6.0: measurement gates on a test's measurement (`test:` on a gate, e.g.
idle current against the last run), and the release workflow refuses a tag whose commit
didn't pass CI.

**Soak across agents (criterion G), 2026-12-08: met.** 100 consecutive runs queued on the Mac
coordinator, alternating the demo firmware's blinky (the Pi's two nRF52840 DKs, 24 and 26 runs)
and the ticker (the Orange Pi's FRDM-MCXA153, 50 runs), in 22 minutes: 100/100 passed, no
retries, nothing flaky or marginal. Toggle period 1.0012-1.0019 s, tick period 0.4970-0.4973 s.

The first attempt failed 2 of 100, both lab timing reported as `failed` by the demo firmware's
blink test: it timed console lines with `t.clock()` on the coordinator (0.4 s of network delay
between agent and coordinator in one run), and its first toggle after a flash arrived late in a
batch with the boot banner (the J-Link's serial port, in the other). The test now skips the
first toggle and times three by `console.matched_at`; the README's and spec's examples that
still used `t.clock()` for console timing were fixed too. Jigworks itself diagnosed both runs as
the test defined them; the lesson is for test authors, and the README states it.

**Clean-environment rehearsal (criterion 1), 2026-12-08: met.** A new user account on the Pi
(no Jigworks venv, home, config or history), the prerequisites the README lists set up first
and untimed (Zephyr v4.2.0 by its getting-started guide, SDK 0.17.2, nrfutil), the Pi's agent
and demo daemon stopped so the boards were free. From `pip install "jigworks[hardware]"`
(0.6.0 from PyPI) to a passing run, following only the README: **3 min 54 s**. `jigworks run`
built for both targets and passed the smoke test on QEMU and on an nRF52840 DK (1 min 49 s).

What it found, all fixed after: the DKs' hub ports were still off from the soak's teardown, and
`init` said only "no board found" (it now names what to check and says to rerun with
`--force`), it didn't notice the ports were off (it now reads the ports' sysfs `disable`
files, which needs neither `uhubctl` nor its permissions), and "exists, kept" didn't mention
`--force`. Console access needed no `dialout` membership: SEGGER's udev rule opens J-Link ports
to everyone (ESP32 USB-UARTs do need it; `lab check` says so). The rehearser knew the tool, so
this checks the docs and the steps, not a newcomer's time (decision 0005).

**Phase 2a closed**: the gate review is [decision 0006](decisions/0006-phase2a-review.md).

---

## 4. Dependencies and parallel work

- M2 → M3 → M4 is a chain (API, then publishing results, then gating who may run).
- M5–M6 needs only M2's API and tokens; it can start after M2 if a second person helps.
- M7's drivers don't depend on the agent (drivers are transport-agnostic), but the `timing` and
  power tests should run through it once it exists.
- Phase 2b may start once the agent is stable (end of M6), per the spec; it is not in this plan.

## 5. Risks

| Risk | Mitigation |
| --- | --- |
| No outside teams by M3: the gate can't start its month | Happened; decision 0005 replaced that part of the gate with a clean-environment rehearsal and a soak across agents |
| Adopters' labs differ from the bench (other hubs, probes, boards) | `init` detection and `lab check` messages are the first thing to fix from adopters' notes; until there are adopters, only the rehearsal (a board family new to it, when available) checks this |
| The remote agent turns timing-sensitive tests flaky | D20: timing runs on the agent (`wait_edge`, `sample`), not through round trips; criterion 4 compares records, including durations |
| Forge API differences eat time | One adapter interface, GitHub first, recorded API fixtures; the second forge only to the depth adopters need |
| Security of a TCP API on a lab network | Tokens with scopes, TLS through a reverse proxy, the API off by default (UDS only) |

## 6. Needs from the maintainer

| What | Needed by |
| --- | --- |
| D12: publish to PyPI and make the repo public (or another way for outside teams to install) | M3 |
| ~~Candidate outside teams~~ (not needed for the gate since decision 0005) | n/a |
| A Nordic PPK2 for the bench | M7 |
| Jumper wires on one nRF52840 DK (P0.03↔P0.04) for the `timing` test | M7 |
| A second machine on the bench network for the daemon (any Linux box or the Mac) | M6 |
| A Slack, Matrix or Zulip webhook for the chat adapter demo | M3 |
